"""Planning docs: a supervisor's plan for a large piece of work, written as
markdown that brindle renders itself (trusted, no frame), read and answered
by the person before any worker starts.

A plan is made only when the person explicitly asked for one (the
``plan``-scoped request grant in brindle.visual_offers): never on the
supervisor's own judgement that a request is large. brindle itself may ask
them, once per big goal (brindle.autopilot.consider_plan_offer): "This looks
big: plan it first?". While that offer is open the session's tasks queue as
behind a plan; Yes grants the plan request and keeps them queued until the
plan is approved, No releases them (``answer_offer``). It is a ``visuals`` row
of kind ``plan`` (so it lists, keeps and exports like any visual) with a
``plans`` row beside it: the markdown, the decisions that shape it with
their alternatives, and the proposed split into workers.

Each explicit ask makes a plan of its own, beside any still open; the
supervisor fills and revises each by its id.

While a session's plan is open or redirected, the plan's own work its agents
assign is queued and stays queued (``holding``; brindle.tasks checks it before any
start). Only the person decides, from the app: Approve and Build releases
that plan's cards. Milestone work without a card waits until no plan is open.
Redirect sends their picks and per-section comments back to the
supervisor as a message from them, for it to publish a new revision. An
approval from an agent is refused. Like the rest of the visualizer, plans
are behind the visuals capability (``visuals.enabled``), but not behind the
Visuals setting: that only governs offers.

A plan shared for team review (brindle.pro.shared_docs) has a build gate
(``gate``): it opens when every required reviewer and org review rule has
signed off the revision on screen. One sign-off counts for every rule it
meets. A reviewer's or rule signer's open comment or suggestion written after
their sign-off is how they ask for changes (the Library has no verdict of its
own), and blocks it too. While the gate is closed Approve is refused and
assign is refused. A shared plan's queued tasks wait for its approval like
any plan's: only that approval checks the Library, starts them and closes the
review.

Queued plan work waits even while the app is closed or the daemon restarts:
nothing starts unapproved. Who may approve is brindle.approval_sources.
Closing a session closes its unapproved plans and leaves the tasks they held
queued for the supervisor's decision (plan_cancel_holds), as a cancel does,
so continuing the session starts none of them on its own."""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, nullcontext, suppress
from functools import cache, partial
from pathlib import Path
from sqlite3 import Row
from tempfile import NamedTemporaryFile
from typing import IO, Any

from brindle import bus, doc_templates, filelock, paths, redact, visual_offers, visuals
from brindle.db import DB, PERSON_SENDER, Agent, Task
from brindle.service.errors import ServiceError

MAX_MARKDOWN = 512 * 1024
MAX_DECISIONS = 12
MAX_WORKERS = 20
MAX_COMMENTS = 50
MAX_LINES = 8          # an option's + or − lines, each
MAX_FILES = 40         # files an option touches, or a worker changes
MAX_PATH = 300
# Comment anchors besides the ## sections (s1, s2, ...): the restated ask,
# the lede, the split, and each decision (decision:<id>), so the person can
# say something on every step of the reader.
ASK = "ask"
LEDE = "lede"
SPLIT = "split"
DECISION = "decision:"
HOLDING = ("open", "redirected", "writing")
# "writing": the empty draft opened when the person asked for a plan, until the supervisor's
# first proposal fills it. "superseded": a draft the person called off before it was written; closed, not approvable.
WRITING = "writing"
SUPERSEDED = "superseded"
# Withdrawn without approval (cancel): closed, not approvable, holds nothing. The tasks it held wait on each
# one's decision (tasks.plan_holds, plan_cancel_holds), not on the plan.
CANCELLED = "cancelled"
# The session ended without approving the plan; its document and shares stay readable.
CLOSED = "closed"
# A row of the build gate.
SIGNED, CHANGES, WAITING, WAIVED = "signed_off", "changes_requested", "waiting", "waived"
_MET = (SIGNED, WAIVED)
_RULE_STATUS = {"met": SIGNED, "waived": WAIVED}   # the Library's policy_reviewers[].status; anything else waits
CONFLICT = "conflict"       # the plan and the Library's copy both changed since they last matched
REFUSED = "refused"         # the Library refused the revision a review waits on; the person can Retry (a plan sync)
# The gate's states that keep a build from starting.
GATE_SHUT = (WAITING, CHANGES, CONFLICT, REFUSED)
# Why the Library couldn't confirm a shared plan's review (plan_shares.unconfirmed), in the person's words.
OFFLINE, SIGN_IN, KEY_UNAVAILABLE, LIBRARY_ERROR, OTHER_ACCOUNT, OTHER_ORG, ACCESS_REFUSED = (
    "offline", "sign_in", "key_unavailable", "library_error", "other_account", "other_org", "access_refused")
TEXT_REFUSED = "text_refused"       # the Library refused the plan's newest text for good (plan_shares.text_refused)
# ... and when it was the firewall in front of it that did (analysis_docs.firewall_refused).
FIREWALL_REFUSED = ("pawdelta.com's firewall refused this revision's content before the Library read it: it refuses "
                    "HTML or SVG markup")
UNCONFIRMED = {
    TEXT_REFUSED: "The Library refused this revision of the plan, so its review can't be confirmed. Edit the "
                  "plan to send a new revision, or stop sharing.",
    ACCESS_REFUSED: "The Library refused this account access to the shared plan, so its review can't be "
                    "confirmed. Stop sharing, or edit the reviewers.",
    OFFLINE: "brindle can't reach the Library right now, so it can't confirm this plan's review.",
    SIGN_IN: "Your brindle sign-in has expired, so the Library can't confirm this plan's review.",
    KEY_UNAVAILABLE: "Your organization's encryption key isn't available, so the Library can't confirm this "
                     "plan's review. Contact your admin.",
    LIBRARY_ERROR: "The Library ran into a problem and couldn't confirm this plan's review.",
    OTHER_ACCOUNT: "This plan was shared from another brindle account. Sign in to that account to confirm its review.",
    OTHER_ORG: "This plan was shared from your account in another organization. Switch to that organization to "
               "see its review and change its reviewers.",
}
# The offer to plan a goal first (goal_doc_requests.offer): plan:open:<id>
# until answered, then plan:accepted (waiting for the plan), plan:planned (a
# plan was proposed) or plan:dismissed. Open and accepted hold the session's
# tasks. The retired analysis-doc offer's values (open:<id>, accepted,
# dismissed) still in old rows mean nothing here: they hold nothing, show no
# card and grant nothing, and (being set) keep that goal from a second offer.
OFFER_OPEN = "plan:open:"
OFFER_ACCEPTED = "plan:accepted"
OFFER_PLANNED = "plan:planned"
OFFER_DISMISSED = "plan:dismissed"
OFFER_YES = ("The person wants to plan this goal first (brindle asked because it looks big). Write a "
             "planning doc with propose_plan before you assign more work; the tasks you assigned meanwhile "
             "start once they approve it.")
OFFER_NO = ("The person chose not to plan this goal first. The tasks you assigned while they decided "
            "start now; carry on.")
log = logging.getLogger(__name__)

_HEADING = re.compile(r"^##\s+(.*?)\s*#*\s*$")
_TOP = re.compile(r"^ {0,3}#\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


# -- the markdown's sections ------------------------------------------------------------


def sections(markdown: str) -> tuple[str, list[dict]]:
    """The text before the first ``##`` heading (the lede), and each ``##``
    section as ``{id, title, markdown}``: what the person's comments anchor
    to. Headings inside fenced code don't count. Ids are ``s1``, ``s2``, ...
    in order, stable for a revision."""
    lede: list[str] = []
    out: list[dict] = []
    fence = None
    for line in markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        f = _FENCE.match(line)
        if f:
            fence = None if fence == f.group(1) else fence or f.group(1)
        m = None if fence or f else _HEADING.match(line)
        if m:
            out.append({"id": f"s{len(out) + 1}", "title": m.group(1), "lines": []})
        else:
            (out[-1]["lines"] if out else lede).append(line)
    return "\n".join(lede).strip(), [{"id": s["id"], "title": s["title"], "markdown": "\n".join(s["lines"]).strip()}
                                     for s in out]


def _title(markdown: str) -> str | None:
    fence = None
    for line in markdown.splitlines():
        f = _FENCE.match(line)
        if f:
            fence = None if fence == f.group(1) else fence or f.group(1)
            continue
        m = None if fence else _TOP.match(line)
        if m and m.group(1).strip():
            return m.group(1).strip()[:visuals.MAX_TITLE]
    return None


# -- checks ------------------------------------------------------------------------------


def _queue_message(c, root_id: str, text: str, *, plan_id: str | None, sender_id: str | None = None) -> int:
    """Queue a plan update for the supervisor in the same transaction ``c``."""
    mid = int(c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,?,?,?)",
                        (DB.live_recipient_tx(c, root_id), sender_id, redact.mask(text), time.time())).lastrowid)
    c.execute("INSERT INTO plan_messages (message_id, plan_id) VALUES (?,?)", (mid, plan_id))
    return mid


def _strings(raw: Any, name: str, most: int, limit: int) -> list[str]:
    """An optional list of short strings (an option's trade-offs, a worker's files): blanks dropped."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > most:
        raise ServiceError("invalid", f"{name} must be a list of at most {most}", 400)
    return [t for t in (visuals._text(s, name, limit) for s in raw) if t]


def _option_extras(raw: list, options: list[dict]) -> list[dict]:
    """A decision's options with what the reader shows on their cards: the
    trade-offs (``pros`` as + lines, ``cons`` as − lines) and the files the
    option ``touches``. All optional: an option without them is just its label."""
    for o, r in zip(options, raw, strict=True):
        o["pros"] = _strings(r.get("pros"), "an option's pros", MAX_LINES, visuals.MAX_LABEL)
        o["cons"] = _strings(r.get("cons"), "an option's cons", MAX_LINES, visuals.MAX_LABEL)
        o["touches"] = _strings(r.get("touches"), "an option's touches", MAX_FILES, MAX_PATH)
    return options


def _decisions(raw: Any, known: set[str] | None = None) -> list[dict]:
    """``known``: the revision's section ids; a decision's ``section`` anchor
    must name one, else (or with none given) it falls to open-questions."""
    from brindle import plan_docs

    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_DECISIONS:
        raise ServiceError("invalid", f"decisions must be a list of at most {MAX_DECISIONS}", 400)
    out, seen = [], set()
    for d in raw:
        if not isinstance(d, dict):
            raise ServiceError("invalid", "each decision is {id, title, options, mine?, challenge?}", 400)
        did = d.get("id")
        if not isinstance(did, str) or not visuals.OPTION_ID.fullmatch(did) or did in seen:
            raise ServiceError("invalid", "each decision needs its own id of 1 to 32 letters, digits, _ or -", 400)
        seen.add(did)
        options = visuals._options(d.get("options"))
        if not options:
            raise ServiceError("invalid", f"decision {did} needs 2 or more options", 400)
        mine = d.get("mine")
        if mine is not None and mine not in {o["id"] for o in options}:
            raise ServiceError("invalid", f"decision {did}'s pick isn't one of its options", 400)
        anchor = d.get("section")
        if not isinstance(anchor, str) or (known is not None and anchor not in known):
            anchor = plan_docs.OPEN_QUESTIONS
        out.append({"id": did, "title": visuals._text(d.get("title"), "a decision's title", visuals.MAX_QUESTION, True),
                    "section": anchor,
                    "options": _option_extras(d["options"], options), "mine": mine,
                    "challenge": visuals._text(d.get("challenge"), "a decision's challenge", visuals.MAX_DETAIL)})
    return out


def _split(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_WORKERS:
        raise ServiceError("invalid", f"split must be a list of at most {MAX_WORKERS} workers", 400)
    out, seen = [], set()
    for w in raw:
        if not isinstance(w, dict):
            raise ServiceError("invalid", "each worker in the split is {id, title, after?, files?, test?}", 400)
        wid = w.get("id")
        if not isinstance(wid, str) or not visuals.OPTION_ID.fullmatch(wid) or wid in seen:
            raise ServiceError("invalid", "each worker in the split needs its own id", 400)
        after = w.get("after") or []
        # Only earlier workers: a split is an order, never a cycle.
        if not isinstance(after, list) or any(a not in seen for a in after):
            raise ServiceError("invalid", f"worker {wid} may only come after workers listed before it", 400)
        seen.add(wid)
        out.append({"id": wid, "title": visuals._text(w.get("title"), "a worker's title", visuals.MAX_LABEL, True),
                    "after": list(after),
                    "files": _strings(w.get("files"), "a worker's files", MAX_FILES, MAX_PATH),
                    "test": visuals._text(w.get("test"), "a worker's test", MAX_PATH)})
    return out


# -- rows --------------------------------------------------------------------------------


def _row(db: DB, plan_id: str, *, check_kept_owner: bool = False) -> dict:
    row = None
    if isinstance(plan_id, str) and visuals.ID.fullmatch(plan_id):
        row = db.conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such plan", 404)
    return _read_plan_row(db, row, check_kept_owner=check_kept_owner)


def _read_plan_row(db: DB, row: Row, *, check_kept_owner: bool = False) -> dict:
    p = dict(row)
    # Older sessions may have closed before plans were closed with them. Present those
    # documents as closed too, without rewriting their contents or shared copies.
    root = db.get_agent(p["root_id"])
    if root is None or root.dismissed_at is not None or root.status == "done":
        if check_kept_owner and p["rev"] > 0:
            from brindle.pro import shared_docs

            account = shared_docs.account()
            current_identity = partial(_kept_identity, cached=True)
            if not kept_owner_ok(p["root_id"], p["owner"], account, current_identity):
                raise ServiceError("not_found", "no such plan", 404)
        if p["state"] in HOLDING:
            p["state"] = CLOSED
    p["decisions"] = json.loads(p["decisions"])
    p["split"] = json.loads(p["split"])
    p["decision"] = json.loads(p["decision"]) if p["decision"] else None
    return p


def get(db: DB, plan_id: str, *, check_kept_owner: bool = False) -> dict:
    """The plan and its visual's row, as ``{**plan, "visual": {...}}``, with
    the current revision's ``lede`` and ``sections`` (brindle.plan_docs).
    Set ``check_kept_owner`` when serving the local reader."""
    from brindle import plan_docs

    p = _row(db, plan_id, check_kept_owner=check_kept_owner)
    p["visual"] = visuals.get(db, p["id"])
    cur = plan_docs.revision(db, p["id"])
    p["lede"], p["sections"] = cur["lede"], cur["sections"]
    return p


ENDED_SESSION_SQL = "(a.id IS NULL OR a.dismissed_at IS NOT NULL OR a.status='done')"


def _kept_identity(*, cached: bool) -> str | None:
    from brindle import signin_pause

    with suppress(Exception):
        got = signin_pause.check("claude", cache=cached)
        if got is not None and got[0].kind == "ok":
            return got[0].ident or None
    return None


def kept_owner_ok(root_id: str, owner: str | None, account: str | None,
                  current_identity: Callable[[], str | None]) -> bool:
    """Check a kept plan against its account or the session's Claude identity."""
    from brindle import company_identity, signin_pause

    if owner and owner != account:
        return False
    recorded = signin_pause.recorded_identity(root_id)
    if not recorded:
        return bool(owner) or (owner == "" and not account)
    current = current_identity()
    return company_identity.matches(recorded, current) if current else bool(owner)


def hidden_kept_plans(db: DB, plan_ids: list[str], *, account: str | None = None) -> set[str]:
    """Written plans from ended sessions hidden from the current account."""
    from brindle.pro import shared_docs

    rows = db.conn.execute(
        "SELECT p.id, p.root_id, p.owner FROM plans p"
        " LEFT JOIN agents a ON a.id=p.root_id"
        " WHERE p.id IN (SELECT value FROM json_each(?)) AND p.rev>0"
        f" AND {ENDED_SESSION_SQL}",
        (json.dumps(plan_ids),)).fetchall()
    if not rows:
        return set()
    account = account or shared_docs.account()

    current_identity = cache(partial(_kept_identity, cached=True))
    return {r["id"] for r in rows if not kept_owner_ok(r["root_id"], r["owner"], account, current_identity)}


def require_kept_owner(db: DB, plan_id: str, *, account: str | None = None) -> None:
    if plan_id in hidden_kept_plans(db, [plan_id], account=account):
        raise ServiceError("not_found", "no such plan", 404)


def _set_archived(db: DB, plan_id: str, archived: bool) -> dict:
    from brindle import identity_lock
    from brindle.pro import shared_docs

    p = _row(db, plan_id, check_kept_owner=True)
    owner = p["owner"]
    if not owner:
        share = db.conn.execute("SELECT owner FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        owner = share["owner"] if share else None
    if owner and owner != shared_docs.account():
        raise ServiceError("not_found", "no such plan", 404)
    if who := identity_lock.locked_by(p["root_id"]):
        raise ServiceError("locked", identity_lock.message(who), 403)
    with db.tx() as c:
        if archived:
            changed = c.execute(
                "INSERT OR IGNORE INTO plan_archives (plan_id, archived_at) SELECT id, ? FROM plans WHERE id=?",
                (time.time(), plan_id),
            ).rowcount
        else:
            changed = c.execute("DELETE FROM plan_archives WHERE plan_id=?", (plan_id,)).rowcount
    if changed:
        bus.publish(db, "library.plan_archive_changed", root_id=p["root_id"], visual=plan_id)
    return {"plan_id": plan_id, "archived": archived}


def archive(db: DB, plan_id: str) -> dict:
    return _set_archived(db, plan_id, True)


def unarchive(db: DB, plan_id: str) -> dict:
    return _set_archived(db, plan_id, False)


def _kept_for_delete(db: DB, plan_id: str) -> dict:
    from brindle.pro import shared_docs

    p = _row(db, plan_id)
    if db.get_agent(p["root_id"]) is not None:
        raise ServiceError("session_exists", "This plan still belongs to a session.", 409)
    if p["rev"] == 0:
        raise ServiceError("not_found", "no such kept plan", 404)
    if db.conn.execute(
            "SELECT 1 FROM plan_shares WHERE plan_id=? UNION ALL SELECT 1 FROM plan_unshares WHERE doc_id=?",
            (plan_id, p["library_doc_id"]),
    ).fetchone():
        raise ServiceError("shared_plan", "This plan is shared. Unshare it first.", 409)
    if db.conn.execute("SELECT 1 FROM plan_library_saves WHERE plan_id=? AND claimed_at>=?",
                       (plan_id, time.time() - shared_docs.CLAIM_FOR)).fetchone():
        raise ServiceError("plan_busy", "This plan is being saved to the Library. Try again in a moment.", 409)
    return p


def delete_kept(db: DB, plan_id: str, delete_library_copy: Callable[[dict, str, str | None], None]) -> dict:
    """Delete a written plan and its Library copy after the session has been removed."""
    from brindle import company_identity, identity_lock, plan_docs, signin_pause
    from brindle.pro import shared_docs

    p = _row(db, plan_id)
    root_id = p["root_id"]
    account = shared_docs.account()
    current_identity = cache(partial(_kept_identity, cached=False))
    who = signin_pause.recorded_identity(root_id)
    if who and not company_identity.matches(who, current_identity()):
        raise ServiceError("locked", identity_lock.message(who), 403)
    if not kept_owner_ok(root_id, p["owner"], account, current_identity):
        raise ServiceError("forbidden", "Only the author can delete this plan.", 403)
    with plan_docs.revision_guard(db, plan_id, deleting=True):
        if _kept_for_delete(db, plan_id) != p:
            raise ServiceError("stale", "This plan changed. Reload it and try again.", 409)
        visual = visuals.get(db, plan_id)
        lock_ids = visuals.plan_visual_deletion_lock_ids(db.conn, plan_id)
        with ExitStack() as locks:
            for visual_id in sorted(lock_ids):
                locks.enter_context(visuals.kept_mutation_lock(db, visual_id))
            delete_library_copy(p, visual["repo_root"], account)
            with db.tx() as c:
                if _kept_for_delete(db, plan_id) != p:
                    raise ServiceError("stale", "This plan changed. Reload it and try again.", 409)
                links = visuals.plan_visual_links(c, plan_id)
                current_candidates = visuals.plan_visual_deletion_candidates(c, p, links)
                if not current_candidates.issubset(lock_ids):
                    raise ServiceError("stale", "This plan changed. Reload it and try again.", 409)
                c.execute("DELETE FROM plans WHERE id=?", (plan_id,))
                removed = visuals.delete_kept_plan_visuals(db, p, links)
            try:
                for removed_visual, kept_repo in removed:
                    visuals.remove_visual_files(removed_visual, kept_repo)
            finally:
                plan_docs.forget_guards(db, [plan_id])
                signin_pause.forget_removed_session(db, root_id)
                for removed_visual, _ in removed:
                    bus.publish(db, "visual.removed", repo_root=removed_visual["repo_root"],
                                root_id=removed_visual["root_id"], visual=removed_visual["id"])
    return {"deleted": plan_id}


def open_offer_id(offer: str | None) -> str | None:
    """The id of an unanswered offer to plan first, from its stored value; None otherwise."""
    return offer[len(OFFER_OPEN):] if offer and offer.startswith(OFFER_OPEN) else None


# The agent_marks kind listing the plans the session's last close closed: what Continue reopens.
CLOSED_MARK = "plans_closed_with_session"


def close_with_session(db: DB, root_id: str, dismissed_at: float | None = None) -> None:
    """Close session ``root_id``'s unfinished plans without approving work or
    withdrawing shared copies. The queued tasks its open plans held stay
    queued for the supervisor's decision, as after a cancel
    (_hold_for_supervisor), whatever the visuals setting is now, so
    continuing the session starts none of them; the supervisor is told which
    at its next turn. ``dismissed_at`` closes the session itself and cancels
    its other unstarted work in the same transaction (agents.close)."""
    from brindle import plan_docs

    at = time.time()
    queued = []
    with db.tx() as c:
        # The stored rows, not open_plans: a dismissed supervisor's plan already reads as closed.
        closing = [dict(r) for r in c.execute(
            f"SELECT id, rev FROM plans WHERE root_id=? AND state IN ({','.join('?' * len(HOLDING))})"
            " ORDER BY created_at, rowid", (root_id, *HOLDING))]
        for plan in closing:
            # One at a time: work behind them all is held with the last one to close.
            held = _hold_for_supervisor(c, root_id, plan["id"], at)
            c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=?", (CLOSED, at, plan["id"]))
            if held:
                queued.append(_queue_message(c, root_id, _cancelled_message(plan, held, None), plan_id=plan["id"]))
        # A second close of a dismissed session finds nothing and keeps the first one's list.
        if closing or not c.execute("SELECT 1 FROM agents WHERE id=? AND dismissed_at IS NOT NULL",
                                    (root_id,)).fetchone():
            db.set_mark_tx(c, root_id, CLOSED_MARK, json.dumps([p["id"] for p in closing]))
        if dismissed_at is not None:
            c.execute("UPDATE agents SET dismissed_at=? WHERE id=?", (dismissed_at, root_id))
            db.cancel_unstarted_tasks(root_id, keep_plan_holds=True)
    for message_id in queued:
        bus.publish_agent(db, "message.queued", root_id, message_id=message_id, sender_id=None)
    for plan in closing:
        plan_docs._changed(db, get(db, plan["id"]), plan["rev"])


def closed_with_session(c, root_id: str) -> list[Row]:
    """The plans continuing session ``root_id`` reopens: those its last close closed. A session
    closed by an older brindle recorded none: its newest plan, if closed."""
    mark = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, CLOSED_MARK)).fetchone()
    wanted = ("id IN (SELECT value FROM json_each(:ids))" if mark else
              "id=(SELECT id FROM plans WHERE root_id=:root ORDER BY created_at DESC LIMIT 1)")
    return c.execute(f"SELECT id, rev, decision FROM plans WHERE root_id=:root AND state=:closed AND {wanted} "
                     "ORDER BY created_at, rowid",
                     {"root": root_id, "closed": CLOSED, "ids": mark["value"] if mark else None}).fetchall()


def reopen_with_session(db: DB, root_id: str) -> list[tuple[str, str, int, float]] | None:
    """Reopen the plans closed with this session and return a rollback receipt.

    Restore each one's previous effective state: writing (no revision yet), redirected
    (the person's decision sent it back), or open. Work held by closing the
    session stays held for the supervisor's decision. The receipt lets a failed
    resume restore closed without overwriting a subsequent plan change.
    """
    from brindle import plan_docs

    receipt = []
    with db.tx() as c:
        reopened_at = time.time()
        for row in closed_with_session(c, root_id):
            sent_back = row["decision"] is not None and json.loads(row["decision"]).get("approved") is False
            state = WRITING if not row["rev"] else "redirected" if sent_back else "open"
            c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=?", (state, reopened_at, row["id"]))
            receipt.append((row["id"], state, row["rev"], reopened_at))
    for plan_id, _, rev, _ in receipt:
        plan_docs._changed(db, get(db, plan_id), rev)
    return receipt or None


def restore_closed_after_failed_resume(db: DB, receipt: list[tuple[str, str, int, float]] | None) -> None:
    """Restore closed only while the exact plan state created by reopening is still current."""
    from brindle import plan_docs

    restored = []
    with db.tx() as c:
        for plan_id, state, rev, reopened_at in receipt or []:
            if c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=? AND state=? AND rev=? AND updated_at=?",
                         (CLOSED, time.time(), plan_id, state, rev, reopened_at)).rowcount:
                restored.append((plan_id, rev))
    for plan_id, rev in restored:
        plan_docs._changed(db, get(db, plan_id), rev)


def open_plans(db: DB, root_id: str) -> list[dict]:
    """Session ``root_id``'s plans the person hasn't approved yet, oldest first. Each is written,
    revised and approved on its own."""
    rows = db.conn.execute(f"SELECT id FROM plans WHERE root_id=? AND state IN ({','.join('?' * len(HOLDING))}) "
                           "ORDER BY created_at, rowid", (root_id, *HOLDING)).fetchall()
    return [p for p in (_row(db, r["id"]) for r in rows) if p["state"] in HOLDING]


def open_plan(db: DB, root_id: str) -> dict | None:
    """The oldest of session ``root_id``'s :func:`open_plans`, for a caller that asks whether it has any."""
    return next(iter(open_plans(db, root_id)), None)


def _review_rows(review: dict) -> tuple[dict[str, bool], list[dict]] | None:
    """The Library's reviewers as ``{sub: required}`` and its policy rules, or
    None when it hasn't answered or a row can't be read: an unreadable rule
    must keep the gate shut, never drop out of it. The Library always sends
    the rules, an empty list when there are none: no list is no answer."""
    from brindle.pro import review_policies

    people, rules = review.get("reviewers"), review.get("policy_reviewers")
    if not isinstance(people, list) or not isinstance(rules, list):
        return None
    out: dict[str, bool] = {}
    for r in people:
        if not isinstance(r, dict) or not isinstance(r.get("sub"), str) or not r["sub"]:
            return None
        out[r["sub"]] = out.get(r["sub"], False) or bool(r.get("required"))
    if not all(review_policies.readable(r) for r in rules):
        return None
    if not review_policies.pending_agrees(review.get("pending_policies"), rules):
        return None
    return out, rules


def demands_review(review: dict) -> bool:
    """Whether a review state has required reviewers or org rules, or can't be
    read well enough to say it doesn't."""
    read = _review_rows(review)
    return read is None or any(read[0].values()) or bool(read[1])


def _signed(review: dict) -> dict[str, float]:
    """Who signed the Library's head revision, and when: sign-offs on older ones don't count."""
    rows = review.get("sign_offs")
    return {s["sub"]: s["at"] if isinstance(s.get("at"), (int, float)) else 0
            for s in (rows if isinstance(rows, list) else [])
            if isinstance(s, dict) and isinstance(s.get("sub"), str) and s.get("rev") == review.get("rev")}


def tally(people: dict[str, bool], rules: list[dict], signed: dict[str, float], asked: dict[str, float],
          current: bool, you: str | None) -> tuple[list[dict], list[dict], list[dict], int, list[str], list[str]]:
    """Count a design's reviewers and org rules: ``(rows, policies, required,
    met, unmet, changes)``. ``signed`` and ``asked`` say when each person
    signed the head revision and last left an open comment or suggestion;
    ``current``: whether rule results describe the revision on screen."""
    from brindle.pro import review_policies

    def asked_since(sub: str) -> bool:
        return sub in asked and asked[sub] > signed.get(sub, -1)

    def status(sub: str) -> str:
        if asked_since(sub):
            return CHANGES
        return SIGNED if sub in signed else WAITING

    rows = [{"sub": sub, "name": None, "required": required, "status": status(sub), "met_by": [], "changes_by": [],
             "meets": [], "you": sub == you} for sub, required in people.items()]
    by_sub = {r["sub"]: r for r in rows}
    policies = []
    for rule in rules:
        name = review_policies.name(rule)
        state = _RULE_STATUS.get(rule.get("status"), WAITING) if current and review_policies.backed(rule) else WAITING
        met_by = rule["met_by"] if current else []
        # A signer who has since asked for changes no longer counts towards the
        # rule, even one who isn't on the reviewer list. A waiver stands.
        withdrawn = [s for s in met_by if asked_since(s)] if state == SIGNED else []
        approvals = rule["approvals"]
        if withdrawn:
            met_by = [s for s in met_by if s not in withdrawn]
            if len(met_by) < approvals:
                state = CHANGES
        policies.append(review_policies.row(rule, state, met_by, withdrawn if state == CHANGES else []))
        listed = [by_sub[s] for s in rule["on_list"] if s in by_sub and by_sub[s]["required"]]
        # Someone already on the list adds no second sign-off, unless their
        # signing didn't meet the rule (an author can't sign for a team's).
        if listed and approvals == 1 and (state in _MET or any(r["status"] != SIGNED for r in listed)):
            for r in listed:
                r["meets"].append(name)
        else:
            rows.append({"sub": None, "name": name, "required": True, "status": state, "met_by": met_by,
                         "changes_by": withdrawn if state == CHANGES else [], "meets": [], "you": False})
    required = [r for r in rows if r["required"]]
    met = sum(r["status"] in _MET for r in required)
    unmet = [r["sub"] or r["name"] for r in required if r["status"] not in _MET]
    changes = [who for r in required if r["status"] == CHANGES for who in ([r["sub"]] if r["sub"] else r["changes_by"])]
    return rows, policies, required, met, unmet, changes


# A caller that doesn't say which plan version is on its screen. None is an answer: it showed none.
NOT_SAID = object()


def _latest_version(c, plan_id: str) -> dict | None:
    """Plan ``plan_id``'s newest version, read on connection ``c`` (DB.latest_plan_version's row)."""
    row = c.execute("SELECT version, rev, state, asked_at, asked_by, approved_at, built_at, paused_at, archived_at,"
                    " library_rev, as_built_commit FROM plan_versions WHERE plan_id=? ORDER BY version DESC LIMIT 1",
                    (plan_id,)).fetchone()
    return dict(row) if row else None


def _next_version(c, plan_id: str, library_rev: int | None = None, versions: list | None = None) -> int:
    """Plan ``plan_id``'s next version number, read on the caller's write transaction: above every
    live and withdrawn one here, and the number the Library gave its private copy. Where the
    Library numbers the plan (``library_numbered``, or the caller passes its view's ``versions``),
    it is the number listed for the exact ``library_rev``, unless that one was withdrawn or is
    used here; else above every number listed, withdrawn too."""
    local = c.execute(
        "SELECT 1 + MAX(COALESCE((SELECT MAX(version) FROM plan_versions WHERE plan_id=?), 0),"
        " COALESCE((SELECT version FROM plan_version_watermarks WHERE plan_id=?), 0),"
        " COALESCE((SELECT accepted_version FROM plan_library_saves WHERE plan_id=?), 0))",
        (plan_id, plan_id, plan_id)).fetchone()[0]
    from brindle import plan_ownership
    from brindle.pro import shared_docs

    if versions is None:
        if not plan_ownership.library_numbered(c, plan_id):
            return local
        share = c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        versions = json.loads(share["review"] or "{}").get("versions") if share else None
    number = shared_docs.approval_number(versions, library_rev)
    if (number is not None and number >= local
            and shared_docs.library_version(versions, library_rev).get("state") != shared_docs.WITHDRAWN):
        return number
    return max([local, *(v["version"] + 1 for v in versions or []
                         if isinstance(v, dict) and type(v.get("version")) is int)])


def _candidate(c, p: dict, rev: int) -> dict:
    """The version plan ``p``'s revision ``rev`` is or, while it is a draft, would be once the
    person approves it (decide asks and approves in one step): the version a verdict on it
    is gated on. A draft's candidate counts only what the Library holds of that revision."""
    latest = _latest_version(c, p["id"])
    if latest is not None and latest["rev"] == rev:
        return latest
    share = c.execute("SELECT local_rev, remote_rev FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    asked = share["remote_rev"] if share and share["local_rev"] == rev else None
    return {"version": _next_version(c, p["id"], asked), "rev": rev, "state": V_ASKING, "library_rev": None,
            "draft": True, "asked_library_rev": asked}


def _refuse_decided_version(c, p: dict, rev: int) -> None:
    """Refuse a verdict on revision ``rev`` once it is a version past asking: approved,
    building, paused or archived, it is decided (a new draft is how to change it)."""
    v = c.execute("SELECT version, state FROM plan_versions WHERE plan_id=? AND rev=? ORDER BY version DESC LIMIT 1",
                  (p["id"], rev)).fetchone()
    if v is not None and v["state"] != V_ASKING:
        raise ServiceError("decided", f"version {v['version']} is already {v['state']}", 409)


def _approve_in(c, db: DB, p: dict, v: dict, at: float, library_rev: int | None = None) -> bool:
    """Claim version ``v``'s approval on connection ``c``: ``asking`` becomes ``approved``,
    or a draft's _candidate is asked and approved at once as a new version (on a live doc,
    at the Library's frozen ``library_rev`` on screen). False when another approval, an
    ask or a build claimed it first."""
    from brindle import plan_docs

    if not v.get("draft"):
        return c.execute("UPDATE plan_versions SET state=?, approved_at=? WHERE plan_id=? AND version=? AND state=?",
                         (V_APPROVED, at, p["id"], v["version"], V_ASKING)).rowcount == 1
    plan_docs.keep(c, plan_docs.revision(db, p["id"], v["rev"]))      # a version points at a stored revision
    claimed = c.execute("INSERT OR IGNORE INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at,"
                        " approved_at, library_rev) VALUES (?,?,?,?,?,?,?,?)",
                        (p["id"], v["version"], v["rev"], V_APPROVED, plan_docs.PERSON, at, at,
                         library_rev if library_rev is not None else v["asked_library_rev"])).rowcount == 1
    if claimed:
        _retire_asks(c, p["id"], v["version"], at)
    return claimed


def _retire_asks(c, plan_id: str, version: int, at: float) -> None:
    """Archive the unapproved requests older than ``version``, which replaces them."""
    c.execute("UPDATE plan_versions SET state=?, archived_at=? WHERE plan_id=? AND version<?"
              " AND state=? AND approved_at IS NULL", (V_ARCHIVED, at, plan_id, version, V_ASKING))


def _version_row(c, plan_id: str, version: int) -> dict | None:
    row = c.execute("SELECT version, rev, state, asked_at, asked_by, approved_at, built_at, paused_at, archived_at,"
                    " library_rev, as_built_commit FROM plan_versions WHERE plan_id=? AND version=?",
                    (plan_id, version)).fetchone()
    return dict(row) if row else None


AS_BUILT_REASON = "Updated to match the code: it needs no approval."


def _gate(c, p: dict, version: dict | None = None) -> dict | None:
    """Plan ``p``'s build gate, read on connection ``c``; None if it isn't
    shared, or its Team plan has ended and that still holds for whoever is
    signed in (shared_docs.lapse_stands), and None while the plan is a draft
    (quiet: docs/design/plan-versions.md). Otherwise it answers for the latest
    version, or for ``version`` (a plan_versions row, or a draft's _candidate):
    sign-offs and rules count only while the Library's head is that version's
    revision, and only the ones given on it, so nothing given on an earlier
    version counts for a later one. An as-built version (plan_as_built) is
    ``closed`` with nothing required: its approvers are told, not asked."""
    from brindle.plan_docs import PERSON, TEAMMATE, live_restore

    row = c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    if row is None:
        return None
    if version is None:
        version = _latest_version(c, p["id"])
        if version is None or version["rev"] != p["rev"]:
            return None     # a draft is quiet: no gate applies until the person asks for approval
    vrev = version["rev"]
    from brindle.pro import analysis_docs, review_policies, shared_docs

    if shared_docs.lapse_stands(row, p):
        return None

    firewalled = row["text_refused"] is not None and analysis_docs.firewall_refused(
        row["text_refused"], {"error": row["text_refused_code"]})
    review = json.loads(row["review"])
    read = _review_rows(review)
    people, rules = read or ({}, [])
    as_built = version.get("as_built_commit") is not None
    if as_built:
        people, rules = dict.fromkeys(people, False), []
    refusal = review.get(review_policies.REFUSED)
    # The version's revision is the Library's head, and, once the version knows its Library rev
    # (frozen there), that rev: a sign-off on another version's rev never counts for this one.
    same_revision = (row["doc_id"] is not None and row["local_rev"] == vrev
                     and review.get("rev") == row["remote_rev"]
                     and version.get("library_rev") in (None, row["remote_rev"]))
    current = read is not None and not refusal and same_revision
    signed = _signed(review) if current else {}
    # Pre-sharing notes stay private. Missing or in-flight links still count:
    # an objection awaiting upload must not leave the build gate open.
    asked: dict[str, float] = {}
    for r in c.execute(
        "SELECT author, MAX(created_at) AS at FROM plan_threads WHERE plan_id=? AND parent_id IS NULL"
        " AND status='open' AND question=0 AND (author=? OR author LIKE ?)"
        " AND id NOT IN (SELECT local_id FROM plan_share_threads WHERE plan_id=? AND remote_id<0 AND status<>?)"
        " AND id NOT IN (SELECT local_id FROM plan_share_threads WHERE plan_id=?"
        " AND remote_id IN (SELECT value FROM json_each(?)))"
        " GROUP BY author", (p["id"], PERSON, TEAMMATE + "%", p["id"], shared_docs.SENDING,
                             p["id"], json.dumps(review.get("earlier_threads", []) if current else []))):
        sub = row["owner"] if r["author"] == PERSON else r["author"][len(TEAMMATE):]
        asked[sub] = max(asked.get(sub, r["at"]), r["at"])
    rows, policies, required, met, unmet, changes = tally(people, rules, signed, asked, current, row["owner"])
    # An approval stands when a decision pick changes after it (decisions stay the author's), but the
    # author is told on that reviewer's row: picks on the Library revision they approved, made after.
    # The row carries that revision, so a reader showing another version never shows it there.
    from brindle.plan_docs import AFTER_APPROVAL, PICK
    head = review.get("rev") if current else None
    repicked = {r["actor"][len(TEAMMATE):] for r in c.execute(
        "SELECT actor FROM plan_history_events WHERE plan_id=? AND kind=? AND version=? AND event_key LIKE ?",
        (p["id"], PICK, head, "%" + AFTER_APPROVAL))} if type(head) is int else set()
    for r in rows:
        if r["sub"] is not None and r["status"] == SIGNED and r["sub"] in repicked:
            r["picked_after"] = head
    if version["state"] == V_ARCHIVED:
        state, reason = "closed", f"Version {version['version']} is archived: a later version replaced it."
    elif as_built:
        state, reason = "closed", AS_BUILT_REASON
    elif p["state"] == "approved" or version["state"] in (V_BUILDING, V_PAUSED):
        state, reason = "closed", "The review is closed: this plan is building."
    elif p["state"] == CLOSED:
        state, reason = "closed", "Closed: its session ended"
    elif p["state"] == "redirected":
        state, reason = CHANGES, "Changes were requested: the build waits for the supervisor's next revision."
    elif (row["doc_id"] is not None and row["local_rev"] != vrev and isinstance(review.get("rev"), int)
          and review["rev"] != row["remote_rev"]):
        state, reason = CONFLICT, (f"A teammate changed this plan in the Library (r{review['rev']}) and it changed "
                                   f"here too, so r{vrev} wasn't sent. Neither copy was overwritten.")
    elif refusal:
        state, reason = WAITING, review_policies.refusal_reason(refusal)
    elif changes:
        state, reason = CHANGES, f"Changes requested by {', '.join(changes)}."
    elif row["doc_id"] is None:
        state, reason = WAITING, "This plan is still being saved to the Library."
    elif row["reviewers_wanted"] is not None:
        state, reason = WAITING, ("The reviewers named while this plan was a draft haven't been asked yet; brindle "
                                  "asks them as soon as it reaches the Library.")
    elif read is None and isinstance(review.get("reviewers"), list):
        state, reason = WAITING, "brindle can't read this plan's org review rules, so the build stays closed."
    elif read is None:
        state, reason = WAITING, "brindle hasn't heard back from the Library about this plan's review yet."
    # With nobody required to review it and no org rule, a revision the Library doesn't have yet
    # holds nothing up (unless it refused this account access: its last answer can't be relied on).
    elif not current and (any(people.values()) or rules or row["access_refused"] is not None):
        if row["text_refused"] is not None:
            why = FIREWALL_REFUSED if firewalled else "The Library refused this revision"
            state, reason = REFUSED, (f"{why}, so sign-offs on it can't be counted. "
                                      "Retry now, or edit the plan to send a new revision.")
        else:
            state, reason = WAITING, ("This revision hasn't reached the Library yet, so sign-offs on it can't be "
                                      "counted.")
    elif unmet:
        state, reason = WAITING, f"Waiting on {', '.join(unmet)} ({met} of {len(required)} required sign-offs)."
    else:
        state, reason = "ready", None
    is_open = p["state"] == "open"
    unconfirmed = None
    # A refusal of access is a way out too: the owner can stop sharing or edit the reviewers. So is
    # the Library refusing the plan's text: until a new revision, its review can't be confirmed.
    held = (row["unconfirmed"] or (ACCESS_REFUSED if row["access_refused"] is not None else None)
            or (TEXT_REFUSED if row["text_refused"] is not None else None))
    if is_open and held is not None:
        message = UNCONFIRMED.get(held, UNCONFIRMED[LIBRARY_ERROR])
        if held == TEXT_REFUSED and firewalled:
            message = (f"{FIREWALL_REFUSED}, so its review can't be confirmed. Edit the plan to send a new "
                       "revision, or stop sharing.")
        unconfirmed = {"reason": held,
                       "message": message,
                       "approval_held": row["approve_wanted"] is not None,
                       "can_stop_sharing": shared_docs.may_stop(row, shared_docs.account()),
                       "can_edit_reviewers": row["doc_id"] is not None}
    wanted = json.loads(row["approve_wanted"] or "{}")
    can_hold = (is_open and current and state == WAITING and bool(unmet) and held is None
                and all(policy["status"] in _MET for policy in policies))
    requests = review.get("change_request_threads") if is_open and same_revision and not refusal else None
    change_threads = [t["id"] for t in c.execute(
        "SELECT t.id FROM plan_share_threads s JOIN plan_threads t ON t.id=s.local_id"
        " WHERE s.plan_id=? AND s.remote_id IN (SELECT value FROM json_each(?)) AND t.status='open' ORDER BY t.id",
        (p["id"], json.dumps(requests)),
    )] if requests else []
    return {"state": state, "reason": reason, "required": len(required), "signed": met, "waiting_on": unmet,
            "change_request_threads": change_threads,
            "has_sign_off": bool(signed),
            "can_hold_approval": can_hold, "approval_held": {"rev": wanted["rev"], "waiting_on": unmet}
            if wanted.get("signoffs") and is_open else None,
            "reviewers": rows, "policies": policies, "unconfirmed": unconfirmed,
            "approval_refused": row["approve_refused"] if is_open else None,
            # The Library has a live draft (shared_docs._remember keeps its marker): approvals are on
            # its frozen versions. Without one, the head revision's sign-offs above are the review.
            "live": isinstance(review.get("draft"), dict),
            # ... and the Library takes a restore into it (POST /restore), unless a version is frozen.
            "live_restore": isinstance(review.get("draft"), dict) and not review["draft"].get("frozen")
            and live_restore(review)}


def gate(db: DB, p: dict) -> dict | None:
    """Plan ``p``'s build gate as ``{state, reason, required, signed,
    waiting_on, reviewers}``, or None if it isn't shared. ``state``: waiting,
    changes_requested, conflict (the plan and the Library's copy both changed),
    refused (the Library refused the revision; a plan sync posts it again),
    ready, or closed once it is building."""
    return _gate(db.conn, p)


def sharing(db: DB, p: dict) -> dict:
    """``{shared, team_ended, draft_reviewers, needs_approvers, live, live_restore}`` for plan ``p``:
    shared, draft or not, unless the Team plan it was shared under has ended and that still holds for
    whoever is signed in (shared_docs.lapse_stands: a personal doc until it comes back); on a shared
    draft, the reviewers named on it, asked when the person asks for approval (shared_docs._wanted);
    whether someone besides the person must approve it (a required reviewer, one named on its draft
    included, or an org rule; only the Library knows the rules, so a shared plan it hasn't answered
    about, or whose rules it refused, counts as needing them); and whether the Library has a live
    draft and takes a restore into it, as the gate says. A draft has no gate to say any of these."""
    from brindle.plan_docs import live_restore
    from brindle.pro import review_policies, shared_docs

    out = {"shared": False, "team_ended": False, "draft_reviewers": [], "needs_approvers": False,
           "live": False, "live_restore": False}
    row = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    if row is None:
        return out
    if shared_docs.lapse_stands(row, p):
        return {**out, "team_ended": True}
    review = json.loads(row["review"] or "{}")
    draft = review.get("draft")
    wanted = shared_docs._wanted_in(row)
    read = _review_rows(review)
    needs = (read is None or bool(review.get(review_policies.REFUSED)) or bool(read[1])
             or any(r.get("required") for r in wanted))
    return {**out, "shared": True, "draft_reviewers": wanted if is_quiet(db, p["id"]) else [],
            "needs_approvers": needs, "live": isinstance(draft, dict),
            "live_restore": isinstance(draft, dict) and not draft.get("frozen") and live_restore(review)}


def gate_shut(db: DB, root_id: str, plan_id: str | None = None) -> dict | None:
    """The oldest of session ``root_id``'s open plans, or its plan ``plan_id``, (with its ``gate``)
    that required reviewers keep from building, whether or not the app is connected."""
    if not visuals.enabled() or not root_id:
        return None
    for plan in open_plans(db, root_id):
        found = gate(db, plan) if plan_id in (None, plan["id"]) else None
        if found and found["state"] in GATE_SHUT:
            return {**plan, "gate": found}
    return None


def holding(db: DB, root_id: str, task_id: str | None = None) -> dict | None:
    """What session ``root_id``'s queued tasks (or its task ``task_id``) wait on, if
    anything: the oldest plan the person hasn't approved yet (for a task, the oldest
    whose own work it is: ``_PLAN_WORK``) or, before one is proposed, brindle's
    offer to plan the goal first, unanswered or accepted (``{"offer": state}``).
    A Yes whose draft hasn't opened also holds the tasks no open plan does.
    During an approval's response write, ``{"approval_reply": True, "plan": plan}``
    briefly holds the session queue. Otherwise, None while the visuals
    capability is off. An app that is closed,
    restarting or not answering holds the work too: it waits until an
    approval source (brindle.approval_sources) releases it, never because
    nobody can answer right now. A plan shared for review is held the same
    way; only the approval checks the sign-offs with the Library and closes
    the review. A building plan holds its work too once the person accepts
    revising it, before its draft is known to be open."""
    from brindle import plan_revision_requests

    if not root_id:
        return None
    enabled = visuals.enabled()
    # The accepted request first: once its draft opens, the plan itself is open.
    revising = plan_revision_requests.unopened(db.conn, root_id=root_id) if enabled else []
    waiting = open_plans(db, root_id) if enabled else []
    opened = {p["id"] for p in waiting}
    waiting += [_row(db, plan_id) for plan_id in revising if plan_id not in opened]
    # Read the delivery hold after the open plans. If approval committed while
    # reading them, the same transaction published its hold.
    if _approval_reply_held(db, root_id):
        return {"approval_reply": True, "plan": next(iter(waiting), None)}
    if not enabled:
        return None
    if waiting:
        held = next((p for p in waiting if task_id is None or is_plan_work(db, task_id, p["id"])), None)
        if held or not db.conn.execute("SELECT 1 FROM visual_plan_asks WHERE root_id=? AND used=0 AND offer=1",
                                       (root_id,)).fetchone():
            return held
    row = db.conn.execute("SELECT offer FROM goal_doc_requests WHERE root_id=? AND (offer LIKE ? OR offer=?)",
                          (root_id, OFFER_OPEN + "%", OFFER_ACCEPTED)).fetchone()
    return {"offer": row["offer"]} if row else None


def _approval_reply_held(db: DB, root_id: str) -> bool:
    leases = db.conn.execute(
        "SELECT h.lease FROM plans p JOIN plan_reply_holds h ON h.plan_id=p.id"
        " WHERE p.root_id=? AND p.state='approved'", (root_id,)
    )
    for row in leases:
        try:
            with open(row["lease"], "rb") as lease:
                filelock.acquire(lease, shared=True, blocking=False)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            continue
    return False


# Use the agent lineage, since nested callers and callers in attached repos
# belong to the same session. UNION also bounds the walk on a cyclic lineage.
_SESSION_CALLERS = (
    "WITH RECURSIVE callers(id) AS ("
    " SELECT ? UNION SELECT a.id FROM agents a JOIN callers c ON a.parent_id=c.id) "
)
# An explicit card owns its task even when the task also serves a milestone. Only milestone
# work without an explicit card waits behind every open plan. A task run alongside any plan (assign's
# outside_plan) is no plan's own work, whatever goal row it gained since.
_PLAN_WORK = (
    "(EXISTS (SELECT 1 FROM plan_tasks WHERE plan_id=? AND task_id=t.id)"
    " OR (EXISTS (SELECT 1 FROM task_milestones WHERE task_id=t.id)"
    " AND NOT EXISTS (SELECT 1 FROM plan_tasks WHERE task_id=t.id)"
    " AND NOT EXISTS (SELECT 1 FROM plan_alongside WHERE task_id=t.id)))"
)
_PLAN_LINKS = ("(SELECT plan_id, task_id FROM plan_tasks"
               " UNION ALL SELECT plan_id, task_id FROM plan_milestone_tasks)")
_CANCELLED_HOLD = "EXISTS (SELECT 1 FROM plan_cancel_holds WHERE task_id=t.id)"


def is_plan_work(db: DB, task_id: str, plan_id: str) -> bool:
    return db.conn.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND {_PLAN_WORK}",
                           (task_id, plan_id)).fetchone() is not None


def holding_count(db: DB, root_id: str, plan_id: str) -> int:
    """Queued tasks plan ``plan_id`` holds for session ``root_id``: 0 unless it is one of the
    :func:`open_plans`. What an ended plan left for the supervisor to decide waits on no plan."""
    if not visuals.enabled():
        return 0
    from brindle import plan_revision_requests

    # An accepted revision request whose draft has yet to open holds its plan's work too.
    if plan_id not in (*(p["id"] for p in open_plans(db, root_id)),
                       *plan_revision_requests.unopened(db.conn, root_id=root_id)):
        return 0
    return db.conn.execute(
        _SESSION_CALLERS +
        "SELECT COUNT(*) FROM tasks t WHERE t.state='pending' AND t.caller_id IN (SELECT id FROM callers)"
        f" AND NOT {_CANCELLED_HOLD} AND {_PLAN_WORK}",
        (root_id, plan_id),
    ).fetchone()[0]


def to_dto(db: DB, p: dict) -> dict:
    from brindle import plan_docs, plan_ownership
    from brindle.pro.shared_docs import author_delivery
    from brindle.service.dto import PlanDTO

    root = p["root_id"]
    queued = holding_count(db, root, p["id"]) if p["state"] in HOLDING or p["state"] == "approved" else 0
    share = sharing(db, p)
    return PlanDTO(id=p["id"], session=p["root_id"], title=p["visual"]["title"], rev=p["rev"],
                   state=p["state"], ask=p.get("ask"), markdown=p["markdown"], split=[],
                   verdict=p["decision"], queued=queued, shared=share["shared"],
                   library_doc=None if share["shared"] else p["library_doc_id"],
                   library_rev=(plan_ownership.saved_rev(db, p["id"])
                                if not share["shared"] and p["library_doc_id"] is not None else None),
                   draft_reviewers=share["draft_reviewers"], live=share["live"], live_restore=share["live_restore"],
                   created_at=p["created_at"], updated_at=p["updated_at"],
                   gate=gate(db, p) if share["shared"] else None,
                   team_ended=share["team_ended"], needs_approvers=share["needs_approvers"],
                   reference=doc_templates.reference_of(db, p["id"]), alongside=alongside(db, p["id"]),
                   outbox=author_delivery(db, p["id"]),
                   paused=pause_notice(db, root, p["id"]),
                   **plan_docs.fields(db, p)).to_json()


def assignment(db: DB, caller: Agent, ref: str) -> tuple[str, str]:
    """An explicit plan-id:split-id reference, scoped to the caller's session."""
    from brindle import autopilot

    pid, _, wid = ref.partition(":")
    p = _row(db, pid)
    if p["root_id"] != autopilot.root_of(db, caller.id) or not any(w["id"] == wid for w in p["split"]):
        raise ServiceError("invalid", "plan_worker must name a split in this session (plan-id:split-id)", 400)
    from brindle import plan_parts

    if why := plan_parts.refusal(db, pid, wid):
        raise ServiceError("not_yours", why, 409)
    return pid, wid


def _task_state(db: DB, task: Task) -> str:
    """Where ``task`` is, as the plan's reader shows it: queued, working, in review, merged or cancelled."""
    if task.state in ("merged", "cancelled"):
        return task.state
    agent = db.get_agent(task.agent_id) if task.agent_id else None
    if agent and (agent.pipeline in ("reviewing", "ready") or (not agent.pipeline and agent.result)):
        return "in review"
    if agent is None and task.state == "started" and task.agent_id:
        return "cancelled"      # its workspace was removed unmerged (a Stop, remove_workspace)
    return "working" if agent else "queued"


def record_alongside(db: DB, plan_id: str, task_id: str, reason: str) -> None:
    """Task ``task_id`` was assigned outside plan ``plan_id`` for ``reason``: it runs at once and the
    plan's reader lists it (``alongside``)."""
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO plan_alongside (plan_id, task_id, reason, created_at) VALUES (?,?,?,?)",
                  (plan_id, task_id, reason, time.time()))


def alongside(db: DB, plan_id: str) -> list[dict]:
    """The tasks the supervisor assigned outside plan ``plan_id`` while it was open, oldest first:
    each one's title (its brief's first line), state, the reason given and whether Stop can act on it."""
    out = []
    for row in db.conn.execute("SELECT task_id, reason FROM plan_alongside WHERE plan_id=? ORDER BY created_at, rowid",
                               (plan_id,)):
        task = db.get_task(row["task_id"])
        if task is None:
            continue
        state = _task_state(db, task)
        out.append({"task_id": task.id, "title": _brief(task), "state": state, "reason": row["reason"],
                     "can_stop": state not in ("merged", "cancelled")})
    return out


def _brief(task: Task) -> str:
    return next((ln.strip() for ln in task.task_text.splitlines() if ln.strip()), task.id)[:120]


def stop_alongside(db: DB, plan_id: str, task_id: str) -> dict:
    """The person's Stop on a task running alongside plan ``plan_id``: a queued task is cancelled
    (tasks._cancel, which tells its caller), a started one has its workspace removed
    (workspaces.remove: its branch is kept unless merged). Never a kill. Returns the plan."""
    from brindle import plan_docs, tasks

    visuals.require_enabled()
    p = get(db, plan_id)
    visuals._unlocked(p["root_id"])
    if db.conn.execute("SELECT 1 FROM plan_alongside WHERE plan_id=? AND task_id=?", (p["id"], task_id)).fetchone() is None:
        raise ServiceError("not_found", "no such task runs alongside this plan", 404)
    reason = f"stopped by the person from plan {p['id']}'s list of work running alongside it"
    # _cancel reads the task again and cancels only a queued one: a task that started
    # meanwhile falls through and is stopped as a started one.
    if not tasks._cancel(db, task_id, reason):
        _remove_started(db, db.get_task(task_id))
    plan_docs._changed(db, p, p["rev"])
    return get(db, p["id"])


def _remove_started(db: DB, task: Task | None) -> None:
    from brindle import workspaces

    if task is None or task.state in ("merged", "cancelled"):
        raise ServiceError("stopped", "this task has already ended", 409)
    agent = db.get_agent(task.agent_id) if task.state == "started" and task.agent_id else None
    ws = db.get_workspace(agent.workspace_id) if agent else None
    if ws is None:
        raise ServiceError("busy", "this task is starting or its workspace is gone; try again in a moment", 409)
    if ws.id == task.caller_ws_id:
        # isolate=false: the worker works in its supervisor's checkout, which Stop never removes.
        raise ServiceError("shared", "this task works in its supervisor's own checkout, so Stop can't remove it", 409)
    try:
        workspaces.remove(db, ws)
    except workspaces.WorkspaceError as e:
        raise ServiceError("kept", str(e), 409) from e


def direct_completion_records(db: DB, p: dict) -> dict[str, Row]:
    """Match direct completions from frozen splits to the work in this revision."""
    from brindle import plan_ownership

    rows = db.conn.execute(
        "SELECT d.worker_id, d.version, d.summary, d.landed, d.completed_at, v.rev, r.split "
        "FROM plan_card_completions d JOIN plan_versions v USING (plan_id, version) "
        "LEFT JOIN plan_revisions r ON r.plan_id=v.plan_id AND r.rev=v.rev "
        "WHERE d.plan_id=? AND v.rev<=? ORDER BY d.version DESC, d.worker_id",
        (p["id"], p["rev"])).fetchall()
    if not rows:
        return {}
    keys = {w["id"]: plan_ownership._work_key(w) for w in p["split"]}
    completed: dict[str, Row] = {}
    renamed: dict[str, Row] = {}
    for row in rows:
        wid = row["worker_id"]
        if row["rev"] == p["rev"]:
            if wid in keys:
                completed.setdefault(wid, row)
            continue
        source = {w["id"]: plan_ownership._work_key(w) for w in json.loads(row["split"] or "[]")}
        key = source.get(wid)
        if key is None:
            continue
        if keys.get(wid) == key:
            completed.setdefault(wid, row)
        elif list(source.values()).count(key) == 1:
            matches = [card for card, work in keys.items() if work == key]
            if len(matches) == 1:
                renamed.setdefault(matches[0], row)
    return {**renamed, **completed}


def direct_completions(db: DB, plan_id: str) -> dict[str, str]:
    return {wid: redact.mask(row["summary"]) for wid, row in direct_completion_records(db, _row(db, plan_id)).items()}


def assignment_already_completed(db: DB, plan_id: str, worker_id: str) -> bool:
    from brindle import plan_progress

    p = _row(db, plan_id)
    if worker_id in direct_completion_records(db, p):
        return True
    built = plan_progress._built_plan(db, p)
    return built["rev"] != p["rev"] and worker_id in direct_completion_records(db, built)


def link_milestone_task(db: DB, caller_id: str, title: str, task_id: str) -> None:
    from brindle import autopilot

    root = autopilot.root_of(db, caller_id)
    with db.tx() as c:
        if c.execute("SELECT 1 FROM plan_tasks WHERE task_id=?", (task_id,)).fetchone():
            return  # A requeued task kept its explicit card.
        _link_milestone(db, c, root, title, task_id)


def _link_milestone(db: DB, c, root: str, title: str, task_id: str) -> None:
    """Link task ``task_id``, assigned for milestone ``title``, to the one card it matches on
    session ``root``'s building versions, in the caller's write transaction ``c``. A version whose
    every card is merged takes it only when no card still being built matches and no plan is open:
    work queued behind an open plan is that plan's, linked at its Build."""
    milestone = next((m for m in db.milestones(root) if m.title == title), None)
    if milestone is None:
        return
    rows = c.execute("SELECT p.id, p.split FROM plans p JOIN plan_versions v "
                     "ON v.plan_id=p.id AND v.rev=p.rev WHERE p.root_id=? AND v.state=?",
                     (root, V_BUILDING)).fetchall()
    building, finished = [], []
    for row in rows:
        done = every_card_merged(_board(db, _row(db, row["id"])))
        (finished if done else building).extend((row, card) for card in json.loads(row["split"]))
    for cards in (building, finished if open_plan(db, root) is None else []):
        tested = [(r, w) for r, w in cards if milestone.check_cmd and w.get("test") == milestone.check_cmd]
        matches = tested if len(tested) == 1 else [(r, w) for r, w in tested or cards if w.get("title") == title]
        if len(matches) == 1:
            row, card = matches[0]
            c.execute("INSERT OR IGNORE INTO plan_milestone_tasks (plan_id,worker_id,milestone_id,task_id) "
                      "VALUES (?,?,?,?)", (row["id"], card["id"], milestone.id, task_id))
        if tested or matches:
            return      # linked, or more than one card it could be


def _link_queued_milestones(db: DB, c, root: str) -> None:
    """Link the milestone work session ``root`` queued before its version was building (before
    Build, or during a pause): link_milestone_task found no building version for it then.
    Work already on a card of its plan keeps that link."""
    from brindle import autopilot, tasks

    for task in db.list_tasks(state=(*tasks.QUEUED, tasks.UNANSWERED)):
        title = db.task_milestone(task.id)
        if not title or not task.caller_id or autopilot.root_of(db, task.caller_id) != root:
            continue
        if c.execute("SELECT 1 FROM plan_tasks WHERE task_id=:task UNION ALL SELECT 1 FROM plan_alongside"
                     " WHERE task_id=:task UNION ALL SELECT 1 FROM plan_milestone_tasks m"
                     " JOIN plans p ON p.id=m.plan_id, json_each(p.split) w"
                     " WHERE m.task_id=:task AND json_extract(w.value, '$.id')=m.worker_id",
                     {"task": task.id}).fetchone() is None:
            _link_milestone(db, c, root, title, task.id)


def card_task_link(db: DB, plan_id: str, worker_id: str) -> Row | None:
    """The task a card shows: its explicit assignment, else the milestone work linked to it, both
    kept across the plan's versions. Milestone work assigned after the explicit one was done takes
    the card over; a cancelled task, or one whose worker is gone, comes last. ``live``: the
    task's work isn't done yet."""
    return db.conn.execute(
        "WITH links AS ("
        " SELECT task_id, 1 AS explicit FROM plan_tasks WHERE plan_id=:plan AND worker_id=:worker UNION ALL"
        " SELECT task_id, 0 FROM plan_milestone_tasks WHERE plan_id=:plan AND worker_id=:worker),"
        " found AS (SELECT l.task_id, l.explicit, t.state, t.created_at,"
        " CASE WHEN t.state='cancelled' THEN 2 WHEN t.state='started' AND t.agent_id IS NOT NULL"
        "  AND a.id IS NULL THEN 1 ELSE 0 END AS dead"
        " FROM links l JOIN tasks t ON t.id=l.task_id LEFT JOIN agents a ON a.id=t.agent_id),"
        " ranked AS (SELECT *, (NOT dead AND state!='merged') AS live,"
        " MAX(CASE WHEN explicit AND NOT dead THEN created_at END) OVER () AS explicit_at FROM found)"
        " SELECT task_id, state, created_at, live FROM ranked"
        " ORDER BY dead, (live AND (explicit OR created_at > COALESCE(explicit_at, 0))) DESC,"
        " explicit DESC, live DESC, created_at DESC, task_id LIMIT 1",
        {"plan": plan_id, "worker": worker_id}).fetchone()


def assigned_task_id(db: DB, plan_id: str, worker_id: str) -> str | None:
    link = card_task_link(db, plan_id, worker_id)
    return link["task_id"] if link and link["state"] != "cancelled" else None


def _board(db: DB, p: dict) -> list[dict]:
    out = []
    milestones = db.milestones(p["root_id"])
    completed = direct_completion_records(db, p)
    for card in p["split"]:
        w = dict(card, state="queued", test_state="not run")
        link = card_task_link(db, p["id"], w["id"])
        done = completed.get(card["id"])
        if done is not None and not (link and link["live"] and link["created_at"] > done["completed_at"]):
            out.append(dict(w, state="merged"))
            continue
        task = db.get_task(link["task_id"]) if link else None
        if task:
            w.update(task_id=task.id, agent_id=task.agent_id, state=_task_state(db, task))
            # Only results for the named proving command count; an unrelated passing
            # check or milestone must never turn this card green.
            results = [(r["checked_at"], bool(r["ok"])) for r in db.conn.execute(
                "SELECT checked_at, ok FROM task_check_outcomes WHERE task_id=? AND command=?",
                (task.id, w.get("test")))]
            title = db.task_milestone(task.id)
            results.extend((m.checked_at, m.status == "passed") for m in milestones
                           if m.checked_at is not None and m.checked_at >= task.created_at
                           and m.title == title and m.check_cmd == w.get("test"))
            if results:
                w["test_state"] = "passing" if max(results, key=lambda r: r[0])[1] else "failing"
        out.append(w)
    from brindle import plan_ownership, plan_parts
    out = plan_ownership.with_handover(db, p, out)      # a build handed from one builder to the next
    return plan_parts.on_board(db, p["id"], out)        # and one several people build, each their parts


def every_card_merged(board: list[dict]) -> bool:
    """Whether the board has cards and each one's work is merged (a cancelled card's isn't done)."""
    return bool(board) and all(w["state"] == "merged" for w in board)


def doc_tasks(db: DB, doc_id: str) -> list[dict] | None:
    """The split of the plan shared as Library doc ``doc_id``, each task with
    its state as the plan's board has it (queued, working, in review, merged
    or cancelled): what the Library reads Building and Shipped from. None when
    no plan on this machine is that doc."""
    row = db.conn.execute("SELECT plan_id FROM plan_shares WHERE doc_id=?", (doc_id,)).fetchone()
    if row is None:
        return None
    try:
        p = _row(db, row["plan_id"])
    except ServiceError:
        return None
    return library_progress(db, p)["tasks"]


def library_progress(db: DB, p: dict) -> dict:
    from brindle.service.dto import DesignTaskDTO

    board = _board(db, p)
    return {"plan_phase": phase_of(p, db.plan_versions(p["id"])),
            "as_built": unbuildable(db, p),     # the Library says As built, not Ready to build
            "tasks": [DesignTaskDTO(id=w["id"], title=w.get("title") or w["id"], state=w["state"]).to_json()
                      for w in board]}


def nothing_to_build(version: int | None = None) -> ServiceError:
    """The refusal to build a version that records the plan as built (plan_as_built)."""
    named = "this version" if version is None else f"version {version}"
    return ServiceError("as_built", f"{named} is the plan as the code has it: there is nothing to build", 409)


def unbuildable(db: DB, p: dict) -> bool:
    """Whether plan ``p`` is as the code has it and was never built: its state is ``approved``,
    but no build started or is to come (plan_as_built._finish), so its review isn't closed."""
    if p["state"] != "approved":
        return False
    latest = db.latest_plan_version(p["id"])
    return latest is not None and latest["as_built_commit"] is not None and latest["built_at"] is None


def _page(title: str, markdown: str) -> str:
    """The plan's page in the visuals store, what Keep copies: brindle's own
    HTML, the markdown escaped as text (it is never parsed as HTML)."""
    return (f"<!doctype html><html><head><meta charset=\"utf-8\"><title>{html_lib.escape(title)}</title>"
            "<style>body{font:14px/1.6 system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 16px}"
            "pre{white-space:pre-wrap;font:inherit}</style></head>"
            f"<body><h1>{html_lib.escape(title)}</h1><pre>{_as_text(markdown)}</pre></body></html>")


# What HTML would read as markup in text: a ``<`` opening a tag, comment or end tag, an ``&``
# opening a character reference. Escaping only these keeps the page within a visual's size for
# any plan within MAX_MARKDOWN (at most three times its size), where escaping every ``<``, ``&``
# and quote could make it six.
_MARKUP = re.compile(r"<(?=[A-Za-z/!?])|&(?=[A-Za-z0-9#])")


def _as_text(markdown: str) -> str:
    return _MARKUP.sub(lambda m: "&lt;" if m.group() == "<" else "&amp;", markdown)


# -- the supervisor proposes ------------------------------------------------------------


_REV_BASE = re.compile(r"r(\d+)")


def _rev_base(base: Any) -> int | None:
    """The revision a ``r<N>`` base names (a solo plan's, from :func:`read_draft`), else None."""
    m = _REV_BASE.fullmatch(base) if isinstance(base, str) else None
    return int(m.group(1)) if m else None


def _keep_acknowledged(parts: list[dict], given: list[dict], ack: dict) -> list[dict]:
    """``parts`` (the proposal after the spine and template filled and pruned
    it) with every section the supervisor passed on unchanged from ``ack``,
    the revision it read, exactly as it is there: a section the person
    cleared stays cleared, rather than coming back as "None." or dropping out."""
    was = {s["id"]: s for s in ack["sections"]}
    same = [s["id"] for s in given if s["id"] in was and all(
        s.get(k) == was[s["id"]].get(k) for k in ("title", "kind", "markdown", "caption"))]
    if not same:
        return parts
    out = [was[s["id"]] if s["id"] in same else s for s in parts]
    order = [s["id"] for s in given]
    for sid in same:
        if any(s["id"] == sid for s in out):
            continue
        # Dropped by the spine or template: back after the section it followed in the proposal.
        before = {*order[:order.index(sid)]}
        at = max((i + 1 for i, s in enumerate(out) if s["id"] in before), default=0)
        out.insert(at, was[sid])
    return out


def _revised_from(db: DB, p: dict, base: Any) -> int:
    """The revision a supervisor's revision of plan ``p`` (no live draft) was
    written from: the ``r<N>`` base :func:`read_draft` gave it, else its own
    last proposal (it has read nothing newer) as of ``p``, the plan as this
    proposal found it: a proposal published since never becomes its base."""
    from brindle import plan_docs

    n = _rev_base(base)
    if n is not None:
        if n > p["rev"]:
            raise ServiceError("invalid", f"base {base} isn't a revision of this plan; read it with read_plan", 400)
        return n
    last = db.conn.execute("SELECT MAX(rev) FROM plan_revisions WHERE plan_id=? AND author=? AND rev<=?"
                           f" AND {plan_docs.REVISION}", (p["id"], plan_docs.SUPERVISOR, p["rev"])).fetchone()[0]
    return p["rev"] if last is None else last


def _refuse_overwrite(c, p: dict, cur: dict, revised_from: int, *, any_author: bool = False) -> None:
    """In the revision's transaction: refuse it (``stale``) when the person
    (or a teammate) made revisions since ``revised_from``, which it would
    silently overwrite. Names the sections they changed. ``any_author``
    (:func:`edit`, which passes on every section it read): a revision the
    supervisor published since refuses it too."""
    from brindle import plan_docs

    # A discarded draft's revisions are history: the text went back to the version's.
    rows = c.execute("SELECT rev, author, changed FROM plan_revisions WHERE plan_id=? AND rev>?"
                     f" AND discarded_at IS NULL AND {plan_docs.REVISION} ORDER BY rev", (p["id"], revised_from)).fetchall()
    rows = [r for r in rows if any_author or r["author"] != plan_docs.SUPERVISOR]
    if not rows:
        return
    if any(r["author"] == plan_docs.SUPERVISOR for r in rows):
        raise ServiceError("stale", f"plan {p['id']} was revised since r{revised_from}, the revision this edit "
                           f"was read from, and the edit would overwrite that revision: send the edit again", 409,
                           rev=rows[-1]["rev"])
    ids = list(dict.fromkeys(s for r in rows for s in json.loads(r["changed"])))
    titles = [plan_docs._title(p, cur, {"kind": "text", "section": s}) for s in ids]
    revs = ", ".join(f"r{r['rev']}" for r in rows)
    raise ServiceError("stale", f"{', '.join(titles)} changed in the person's edits ({revs}) since r{revised_from}, "
                       f"the revision yours was written from, and it would overwrite them: read the plan with "
                       f"read_plan(plan_id=\"{p['id']}\"), revise its text and pass the base it gives", 409,
                       rev=rows[-1]["rev"], sections=ids)


NEW_PLAN = "new"    # propose's ``plan_id`` for a plan of its own while a draft waits


def _draft_waiting(ids: list[str]) -> ServiceError:
    return ServiceError("draft_waiting", f"planning drafts waiting (oldest first): {', '.join(ids)}. To write one, "
                        "pass its id as plan_id, as the message that opened it names it. For a separate plan the "
                        f'person asked for, pass plan_id="{NEW_PLAN}"', 409)


def propose(db: DB, caller: Agent | None, markdown: str, decisions: Any = None, split: Any = None,
            title: str | None = None, plan_id: str | None = None, ask: Any = None,
            sections: Any = None, base: Any = None, *, keep: bool = False) -> dict:
    """The session's supervisor proposes a plan, or (``plan_id``) writes one of its
    plans: the empty draft an ask opened, or a new revision of an open or
    redirected one. Neither needs a fresh ask. A new plan spends the person's
    request (their ask for a planning doc), whatever other plans are open.
    While a draft waits, ``plan_id`` is required: a draft's id, or ``NEW_PLAN``
    for a separate plan. brindle never picks by what the text says.
    ``ask``: the person's request restated in the supervisor's words, shown
    on every step of the reader for them to correct. ``sections``: the doc
    as sections, markdown or diagrams (brindle.plan_docs.parse_sections);
    then ``markdown`` is only the text before them (the title and lede).
    Without it, the markdown's ``##`` headings make the sections.

    A shared plan with a live draft takes no revision: the supervisor writes
    into the draft, against ``base``, the text :func:`read_draft` handed it
    (plan_docs.supervise), and the plan is open for the person again. The
    result's ``draft_write`` says what went in and what became suggestions.
    Any other revision replaces the doc: it is written from ``base`` (the
    ``r<N>`` :func:`read_draft` gave), or else from the supervisor's own last
    revision, and is refused (``stale``) if the person edited it since. In a
    revision of an imported plan, a worker whose work the previous builder
    merged is kept as it was (plan_ownership.keep_inherited): the result's
    ``kept_inherited`` names those the revision dropped or changed.
    ``keep`` (:func:`edit`): a revision's ``decisions``, ``split`` or ``ask``
    left None stays the plan's own, and isn't counted as a change; with no
    ``title`` the plan keeps the one it has. ``base`` may then be the live
    draft as this call looked at it (plan_docs.look), which stores no base."""
    from brindle import inbox_team, plan_docs

    visuals.require_enabled()
    root, _ws = visuals._session(db, caller)
    if caller.id != root.id:
        raise ServiceError("forbidden", "only the session's supervisor proposes a plan", 403)
    if sections is not None:
        parts = plan_docs.parse_sections(sections)
        # The bodies as sent, before trimming: a section carried forward verbatim from read_plan
        # (an indented code block, say) is recognised by its exact text (_keep_acknowledged).
        sent = [{**s, "markdown": plan_docs._body_text(raw.get("markdown"), f"section {s['id']}",
                                                       plan_docs.MAX_SECTION)} for s, raw in zip(parts, sections)]
        sent_lede = plan_docs._body_text(markdown, "markdown", MAX_MARKDOWN)
        lede = sent_lede.strip()
        markdown = plan_docs.render(lede, parts)
    elif not isinstance(markdown, str) or not markdown.strip():
        raise ServiceError("invalid", "markdown is required", 400)
    else:
        markdown = markdown.strip()
        lede, parts = plan_docs.from_markdown(markdown)
        sent, sent_lede = parts, None
    separate = plan_id == NEW_PLAN
    if separate:
        plan_id = None
    draft_row = None
    if plan_id is None:
        # An ask whose draft hasn't opened yet gets it now: a proposal answers an ask only by naming
        # its draft, never by spending whichever is left.
        asks = visual_offers.unopened_asks(db.conn, root.id)
        opened = [vid for at in asks if (vid := begin(db, root.id, asked_at=at))]
        if opened and separate:
            raise _draft_waiting(opened)    # the person's ask is one of these: name it
    if not separate:
        drafts = db.conn.execute("SELECT id FROM plans WHERE root_id=? AND state=? AND id=COALESCE(?,id)"
                                 " ORDER BY created_at, rowid", (root.id, WRITING, plan_id)).fetchall()
        if drafts and plan_id is None:
            raise _draft_waiting([d["id"] for d in drafts])
        draft_row = drafts[0] if drafts else None
    fill = draft_row is not None
    if fill:
        plan_id = None
    # The doc format: a new plan starts from the default template, a revision keeps the one
    # its plan was written with; either way a required heading left out comes back, empty.
    where = doc_templates.store()
    fmt = None if plan_id else doc_templates.resolve(where=where)
    template = doc_templates.default_template(fmt) if fmt else (doc_templates.of(db, plan_id) or {}).get("template")
    # With no custom template, a new plan or a revision of one already on the spine follows the
    # design-doc spine (an older free-form plan keeps its sections as they are).
    on_spine = plan_id is not None and any(
        s["id"] in plan_docs.SPINE for s in plan_docs.revision(db, plan_id)["sections"])
    # A solo plan revised from the revision read_plan gave (base r<N>): what the supervisor passed
    # on unchanged keeps that revision's text through the spine and template below.
    acknowledged = None
    if plan_id is not None and _rev_base(base) is not None:
        try:
            acknowledged = plan_docs.revision(db, plan_id, _rev_base(base))
        except ServiceError:
            acknowledged = None
    passed = plan_docs.design_doc(sent, map_only=True) if acknowledged else []
    if plan_id is None or on_spine:
        parts = plan_docs.design_doc(parts, force=not template, map_only=bool(template))
        markdown = plan_docs.render(lede, parts)
    own = {s["id"] for s in parts}
    parts, added = doc_templates.apply(template, parts)
    if added:
        # A heading the template brought in empty takes its spine id too (Open questions stays one section).
        parts = plan_docs.canonical_ids(parts, {s["id"] for s in parts} - own)
    if template:
        # An optional extra (audience, architecture, tech stack) with nothing in it is never stored,
        # whether the supervisor left it empty or the template brought it in; a required one stays,
        # empty, for sign-off to ask for.
        required = {doc_templates._key(t["title"]) for t in template["sections"] if t.get("required")}
        kept = [s for s in parts if not plan_docs.empty_extra(s) or doc_templates._key(s["title"]) in required]
        added = added or len(kept) != len(parts)
        parts = kept
    if acknowledged is not None:
        restored = _keep_acknowledged(parts, passed, acknowledged)
        added = added or restored != parts
        parts = restored
        if sent_lede is not None and sent_lede == acknowledged["lede"] and lede != sent_lede:
            lede, added = sent_lede, True    # the lede carried forward verbatim, whitespace and all
    if added:
        markdown = plan_docs.render(lede, parts)
    if len(markdown.encode("utf-8")) > MAX_MARKDOWN:
        raise ServiceError("too_big", f"a plan may be at most {MAX_MARKDOWN // 1024} KB of markdown", 400)
    # With keep, None is what wasn't passed: an empty list or ask clears the plan's, and is named on a live draft.
    given = [name for name, raw in (("decisions", decisions), ("split", split), ("ask", ask))
             if (raw is not None if keep else raw)]
    kept_title = None
    if keep and plan_id is not None:
        # What the caller left out is the plan's own, put through the same rules as any revision's
        # (a decision whose section went is re-anchored) but never named as the supervisor's change.
        held = plan_docs.revision(db, plan_id)
        decisions, split, ask = (held[name] if raw is None else raw for name, raw in (
            ("decisions", decisions), ("split", split), ("ask", ask)))
        # The title the plan shows now (its visual's: a live draft's write renames only that).
        kept_title = plan_docs._current_visual_title(db, plan_id, held["rev"]) or held["title"]
    decisions, split = _decisions(decisions, {s["id"] for s in parts}), _split(split)
    own_target = False
    if any(d["section"] == plan_docs.OPEN_QUESTIONS for d in decisions) and not any(
            s["id"] == plan_docs.OPEN_QUESTIONS for s in parts):
        # A custom template or an older free-form plan may have no Open questions: unanchored
        # decisions still need a target.
        parts = [*parts, {"id": plan_docs.OPEN_QUESTIONS, "title": plan_docs.TITLES[plan_docs.OPEN_QUESTIONS],
                          "kind": "markdown", "markdown": "None.", "caption": None}]
        markdown = plan_docs.render(lede, parts)
        # Added for decisions the caller never passed (keep): the target is brindle's doing, not
        # a section the supervisor added, so a live draft's change note leaves it out.
        own_target = keep and "decisions" not in given
    ask = visuals._text(ask, "ask", visuals.MAX_NOTE)
    title = visuals._text(title, "title", visuals.MAX_TITLE) or kept_title or _title(markdown) or "Plan"
    visuals._refuse_secrets([
        ("the plan", markdown), ("the title", title), ("the ask", ask),
        *((f"decision {d['id']}", "\n".join([d["title"], d["challenge"] or "",
                                              *(f"{o['label']}\n{o['detail'] or ''}\n" + "\n".join(
                                                  o["pros"] + o["cons"] + o["touches"]) for o in d["options"])]))
          for d in decisions),
        *((f"worker {w['id']}", "\n".join([w["title"], w["test"] or "", *w["files"]])) for w in split)])
    if plan_id is not None:
        current = _row(db, plan_id)
        if current["root_id"] != root.id:
            raise ServiceError("not_found", "no such plan in this session", 404)
        if current["state"] == SUPERSEDED:
            raise ServiceError("superseded", "the person asked for a newer plan; that one is closed", 409)
        if current["state"] == CANCELLED:
            raise ServiceError("cancelled", "that plan was cancelled; propose a new plan instead", 409)
        if current["state"] == CLOSED:
            raise ServiceError("closed", "that plan closed with its session; propose a new plan instead", 409)
        if current["state"] not in HOLDING:
            if current["state"] == "approved" and phase(db, plan_id) == P_BUILDING:
                raise ServiceError("approved", "this version is building. Use request_plan_revision to ask "
                                   "the person to open a draft for changes.", 409)
            raise ServiceError("approved", "that plan is approved; propose a new plan instead", 409)
    replaced = plan_docs.revision(db, plan_id) if plan_id else None
    previous = {s["id"]: s for s in replaced["sections"]} if replaced else {}
    replica = plan_docs.draft(db, current) if plan_id else None
    if replica is not None and not base:
        raise ServiceError("base_required", "this plan is co-edited in a live draft: read it with "
                           "read_plan and pass the base it gives, so what others wrote since stays", 409)
    # A plan with no live draft: the revision this one was written from, so the person's own
    # edits since (which it would overwrite) refuse it instead of being lost.
    revised_from = _revised_from(db, current, base) if plan_id and replica is None else None
    # An imported plan: the work its previous builder merged stays as it was merged (that is history).
    kept_inherited: list[str] = []
    if plan_id and replica is None:
        from brindle import plan_ownership

        split, kept_inherited = plan_ownership.keep_inherited(db, plan_id, split)
    drafted: dict = {}
    # A draft holds only text: what else the supervisor changed is named, not applied.
    off_draft = [name for name, new in (("decisions", decisions), ("split", split), ("ask", ask))
                 if name in given and replaced and new != replaced[name]]

    def write_draft(c, vid: str, visual_rev: int) -> None:
        # The draft continues this revision: a freeze since, or an approval, refuses the write.
        if not c.execute("UPDATE plans SET state='open', decision=NULL, updated_at=? WHERE id=? AND rev=?"
                         " AND state IN ('open','redirected')", (time.time(), vid, current["rev"])).rowcount:
            raise ServiceError("stale", "the plan changed meanwhile; read it again with read_plan", 409)
        inbox_team.remember_handled_changes(c, vid)
        drafted.update(draft_change(c))

    settled: list[int] = []
    numbered: list[bool] = []
    owner = None
    if not plan_id or fill:
        from brindle.pro import shared_docs

        account = db.conn.execute("SELECT owner FROM supervisor_accounts WHERE agent_id=?", (root.id,)).fetchone()
        owner = account["owner"] if account else shared_docs.account() or ""

    def write(c, vid: str, visual_rev: int) -> None:
        now = time.time()
        # The plan's revisions count the person's own edits too, so they run
        # ahead of its visual's (the supervisor's publications).
        rev = 1 if visual_rev == 1 or fill else db.next_plan_rev(c, vid)
        args = (rev, markdown, json.dumps(decisions), json.dumps(split), ask, now)
        if fill:
            if not c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, updated_at=?,"
                             " owner=?, state='open' WHERE id=? AND state=?", (*args, owner, vid, WRITING)).rowcount:
                raise ServiceError("stale", "the draft changed meanwhile; propose again", 409)
        if visual_rev == 1 or fill:
            if not fill:
                if not separate and (waiting := c.execute(
                    "SELECT id FROM plans WHERE root_id=? AND state=?", (root.id, WRITING)).fetchall()):
                    raise _draft_waiting([d["id"] for d in waiting])    # one opened meanwhile
                c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, ask, state, created_at,"
                          " updated_at, owner) VALUES (?,?,?,?,?,?,?,'open',?,?,?)",
                          (vid, root.id, *args[:5], now, now, owner))
            numbered.append(doc_templates.start(c, vid, template, fmt and fmt["naming"]["reference"], now))
            settled.append(settle_plan_offer(c, root.id))
        else:
            if revised_from is not None:
                _refuse_overwrite(c, current, replaced, revised_from, any_author=keep)
            # The revision this one replaces, read under the write lock: a draft may have been started since
            # ``replaced`` was read. Its title is from that read, as the publication has set the new one.
            plan_docs.keep(c, {**plan_docs.revision(db, vid), "title": replaced["title"]})
            # Only a plan still waiting on the person takes a revision: one
            # approved since the check above stays approved.
            changed = c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, updated_at=?,"
                                " state='open',"
                                " decision=NULL WHERE id=? AND state IN ('open','redirected')", (*args, vid)).rowcount
            if not changed:
                raise ServiceError("approved", "that plan is approved; propose a new plan instead", 409)
            inbox_team.remember_handled_changes(c, vid)
        plan_docs.insert_revision(c, vid, rev, plan_docs.SUPERVISOR, "proposal", lede, parts, markdown, decisions,
                                  split, ask, [s["id"] for s in parts if previous.get(s["id"]) != s], now,
                                  title=title)

    try:
        if replica is not None:
            theirs = [s for s in parts if s["id"] != plan_docs.OPEN_QUESTIONS] if own_target else parts
            draft_lede = lede
            if keep and sent_lede is not None:
                # An edit passes on every section as it read it: text it only trimmed goes back
                # as the draft has it, so what the edit didn't touch isn't rewritten.
                raw = {s["id"]: s["markdown"] for s in sent}
                theirs = [{**s, "markdown": raw[s["id"]]} if s["id"] in raw and raw[s["id"]].strip() == s["markdown"]
                          else s for s in theirs]
                draft_lede = sent_lede if sent_lede.strip() == lede else lede
            draft_change = plan_docs.supervise(db, current, replica, base, replaced, draft_lede, theirs, off_draft)
        with plan_docs.revision_guard(db, plan_id) if plan_id else nullcontext():
            v = visuals.publish(db, caller, title, _page(title, markdown),
                                visual_id=draft_row["id"] if fill else plan_id, kind="plan",
                                extra=write if replica is None else write_draft,
                                about=f"{title}\n{lede}"[:300])
    except ServiceError as e:
        if e.code == "visual_request_required":
            if still_open := open_plans(db, root.id):
                raise ServiceError("open_plan", f"plan {', '.join(p['id'] for p in still_open)} is still open: revise "
                                   "it with plan_id. Another plan needs the person to ask for one: if they clearly "
                                   "did, tell them brindle refused it", 409) from e
            raise ServiceError("plan_request_required", "a plan needs the person to ask for one: propose_plan "
                               "only after they asked for a plan or said yes to planning the goal first", 403) from e
        raise
    if any(numbered):
        # Taken once the plan exists, so a refused proposal never spends a number.
        doc_templates.number(db, v["id"], where)
    if any(settled):
        bus.publish_agent(db, "autopilot.goal", root.id)   # the offer's card goes
    if replica is not None:
        p = get(db, v["id"])
        plan_docs._changed(db, p, p["rev"])
        return {**p, "draft_write": drafted}
    p = get(db, v["id"])
    plan_docs._changed(db, p, p["rev"])
    return {**p, "kept_inherited": kept_inherited} if kept_inherited else p


def settle_plan_offer(c, root_id: str, *, drafted: bool = False) -> int:
    """The current goal has a plan, whether proposed here or brought here to build.
    The plan itself replaces the offer to plan first: an open one too (the person asked
    for a plan in their own words), and with no offer before it, so growing the goal
    later never offers to plan what already has a plan. ``drafted``: the plan is only
    an empty draft, which settles an open offer and nothing else. A Yes whose own draft hasn't
    opened keeps its hold: this plan is another."""
    if drafted:
        return c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND offer LIKE ?",
                         (OFFER_PLANNED, root_id, OFFER_OPEN + "%")).rowcount
    c.execute("INSERT OR IGNORE INTO goal_doc_requests (root_id, requested) "
              "SELECT root_id, 0 FROM autopilot WHERE root_id=?", (root_id,))
    return c.execute(
        "UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND (offer IS NULL OR offer LIKE ? OR (offer=?"
        " AND NOT EXISTS (SELECT 1 FROM visual_plan_asks WHERE root_id=? AND used=0 AND offer=1)))",
        (OFFER_PLANNED, root_id, OFFER_OPEN + "%", OFFER_ACCEPTED, root_id)).rowcount


def begin(db: DB, root_id: str, asked_at: float | None = None) -> str | None:
    """The person asked for a plan (a message, or Yes to the offer to plan the goal): open the
    plan now, as an empty draft the supervisor is writing, and return its id. The supervisor's
    first propose_plan fills it. Each ask opens its own, beside any the session has open, dated
    ``asked_at``, when the person made it.

    The ask was recorded in the transaction that took the message (visual_offers._add_ask), so a
    restart or a failure here leaves it for a proposal to use. The draft uses it in its own
    transaction: one already used, or called off, opens nothing."""
    if not visuals.enabled():
        return None
    root = db.get_agent(root_id)
    if root is None:
        return None

    queued: list[int] = []

    def claim(c) -> None:
        if asked_at is not None and not visual_offers._claim_ask(c, root_id, asked_at):
            raise ServiceError("exists", "that ask was already used or called off", 409)
        visual_offers._allow_plan(c, root_id)

    def write(c, vid: str, visual_rev: int) -> None:
        now = time.time()
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, ask, state, created_at,"
                  " updated_at) VALUES (?,?,0,'','[]','[]',NULL,?,?,?)",
                  (vid, root_id, WRITING, now if asked_at is None else asked_at, now))
        settle_plan_offer(c, root_id, drafted=True)
        queued.append(_queue_message(
            c, root_id, f"Planning draft {vid} is open. If the person explicitly asked for a planning document "
            f"or accepted a planning offer, fill the draft with propose_plan using plan_id={vid!r}. "
            f"If neither happened, close the draft with withdraw_plan(plan_id={vid!r}).", plan_id=vid))

    try:
        v = visuals.publish(db, root, "Plan", _page("Plan", "The supervisor is writing this plan."),
                            kind="plan", extra=write, infer_intent=False, grant=claim)
    except ServiceError as e:
        if e.code == "exists":
            return None
        log.warning("brindle: couldn't open a planning draft for %s (%s): %s", root_id, e.code, e.message)
        raise
    bus.publish_agent(db, "message.queued", root_id, message_id=queued[0], sender_id=None)
    bus.publish_agent(db, "autopilot.goal", root_id)
    bus.publish_agent(db, "plan.requested", root_id, visual=v["id"])
    return v["id"]


def draft_to_cancel(db: DB, root_id: str, until: float | None = None) -> dict | None:
    """The draft a cancel in chat calls off. Chat supplies no plan id, so only the session's one
    unapproved plan, still being written: another could be the intended target. ``until``: when the
    cancel was sent; a plan asked for after that isn't one it could have meant."""
    from brindle import sessions

    live = [_row(db, pid) for pid in sessions.live_plans(db, root_id, sessions.UNAPPROVED_PLAN_STATES)]
    sent = [p for p in live if until is None or p["created_at"] <= until]
    return sent[0] if len(sent) == 1 and sent[0]["state"] == WRITING else None



def read_draft(db: DB, caller: Agent | None, plan_id: str, *, hand_over: bool = True) -> dict:
    """The session's supervisor reads its plan as it stands. A shared plan's
    live draft is read once the person has sent it back (Request changes):
    the text others write there reaches it only then. Any other plan reads
    its current revision, the person's own edits included. Returns the doc as
    propose takes it (lede, sections with their ids, decisions, split, ask)
    and ``base``, which the revision names: the draft's (plan_docs.hand_over),
    or ``r<N>``, the revision read. ``hand_over=False`` only looks: nothing is
    written, and a live draft's ``base`` is its text as looked at
    (plan_docs.look), good for a write in the same call (:func:`edit`)."""
    from brindle import plan_docs

    visuals.require_enabled()
    root, _ws = visuals._session(db, caller)
    p = _row(db, plan_id)
    if caller.id != root.id or p["root_id"] != root.id:
        raise ServiceError("not_found", "no such plan in this session", 404)
    replica = plan_docs.draft(db, p)
    if replica is None:
        cur = plan_docs.revision(db, p["id"])
        base = f"r{cur['rev']}"
    elif p["state"] != "redirected":
        raise ServiceError("not_sent", "the person hasn't sent this plan back to you; wait for Request changes", 409)
    elif hand_over:
        base, cur = plan_docs.hand_over(db, p, replica)
    else:
        base, cur = plan_docs.look(db, p, replica)
    return {"plan_id": p["id"], "rev": p["rev"], "base": base, "lede": cur["lede"], "ask": cur["ask"],
            "sections": [{k: s[k] for k in ("id", "title", "kind", "markdown", "caption")} for s in cur["sections"]],
            "decisions": cur["decisions"], "split": cur["split"]}


_EDIT_OPS = ("replace", "add", "remove", "lede")
# Edits in this process (an MCP server runs tool calls in threads) read and write one at a time,
# so each applies to the plan as the one before left it. Across processes, propose refuses an
# edit whose base a revision has followed since (_refuse_overwrite).
_EDITING = threading.RLock()


def _check_edits(edits: Any) -> None:
    """What an edit list must be whatever the plan holds: refused before the plan is read."""
    if not isinstance(edits, list) or not edits:
        raise ServiceError("invalid", "edits must be a non-empty list", 400)
    for e in edits:
        op = e.get("op") if isinstance(e, dict) else None
        if op not in _EDIT_OPS:
            raise ServiceError("invalid", "an edit's op is replace, add, remove or lede", 400)
        if op == "lede":
            if not isinstance(e.get("markdown"), str):
                raise ServiceError("invalid", "a lede edit needs its markdown: the text before the sections "
                                   "(an empty string clears it)", 400)
        elif not isinstance(e.get("id"), str) or not e["id"]:
            raise ServiceError("invalid", f"a {op} edit needs the section's id, a string", 400)
        if op == "add" and e.get("after") is not None and not isinstance(e["after"], str):
            raise ServiceError("invalid", "an add edit's after is a section's id, a string", 400)


def _apply_edits(plan_id: str, edits: list[dict], lede: str, sections: list[dict]) -> tuple[str, list[dict]]:
    """The lede and sections with ``edits`` (:func:`_check_edits`) applied in order."""
    sections = [dict(s) for s in sections]

    def at(section_id: str) -> int:
        for i, s in enumerate(sections):
            if s["id"] == section_id:
                return i
        raise ServiceError("invalid", f"no section {section_id!r} in plan {plan_id}: read_plan lists its sections", 400)

    for e in edits:
        op = e["op"]
        fields = {k: e[k] for k in ("title", "kind", "markdown", "caption") if e.get(k) is not None}
        if op == "lede":
            lede = e["markdown"]
        elif op == "replace":
            sections[at(e["id"])].update(fields)
        elif op == "remove":
            del sections[at(e["id"])]
        else:
            if any(s["id"] == e["id"] for s in sections):
                raise ServiceError("invalid", f"section {e['id']!r} is already in plan {plan_id}: replace it", 400)
            where = at(e["after"]) + 1 if e.get("after") is not None else len(sections)
            sections.insert(where, {"id": e["id"], "kind": "markdown", "markdown": "", "caption": None, **fields})
    return lede, sections


def edit(db: DB, caller: Agent | None, plan_id: str, edits: Any, decisions: Any = None, split: Any = None,
         title: str | None = None, ask: Any = None) -> dict:
    """The session's supervisor revises its plan by naming only what changes:
    ``edits`` are applied in order to the plan as it stands (:func:`read_draft`)
    and the result goes through :func:`propose` against that reading's base, so
    every rule of a full revision holds. Each edit has an ``op``: ``replace``
    (section ``id``; the fields given replace its own), ``add`` (a new section
    ``id`` with a title, placed after section ``after``, else last), ``remove``
    (section ``id``) or ``lede`` (``markdown``, the text before the sections;
    an empty string clears it). ``replace``, ``add`` and ``remove`` need the
    section's ``id``, a string, and ``lede`` its ``markdown``. A section id
    that isn't there (or, for ``add``, already is) refuses the whole edit.
    ``decisions``, ``split`` and ``ask`` replace the plan's when given, and
    are kept when not (never counted as the supervisor's change). The title
    is kept too, unless ``title`` gives a new one or a ``lede`` edit leaves
    the lede with a ``#`` heading, which is then the title.

    The plan is read and written in this one call, so a live draft is only
    looked at (plan_docs.look), never handed over: an edit, refused or not,
    leaves the bases :func:`read_draft` handed the supervisor as they were."""
    _check_edits(edits)
    with _EDITING:
        cur = read_draft(db, caller, plan_id, hand_over=False)
        lede, sections = _apply_edits(plan_id, edits, cur["lede"], cur["sections"])
        if not title and any(e["op"] == "lede" for e in edits):
            title = _title(lede)
        return propose(db, caller, lede, decisions, split, title, plan_id, ask,
                       sections=sections, base=cur["base"], keep=True)


def reply(db: DB, caller: Agent | None, plan_id: str, thread_id: Any, text: Any, *, resolve: bool = False) -> int:
    """The session's supervisor answers a thread the person opened on its
    plan's doc (a comment or a suggestion). Returns the reply's id."""
    from brindle import plan_docs

    visuals.require_enabled()
    root, _ws = visuals._session(db, caller)
    p = _row(db, plan_id)
    if caller.id != root.id or p["root_id"] != root.id:
        raise ServiceError("forbidden", "only the session's supervisor answers on its plan", 403)
    if resolve:
        raise ServiceError("forbidden", "only people can resolve plan comments", 403)
    thread = plan_docs._thread(db, p, thread_id)
    from brindle.pro import doc_questions

    # A question asked here is answered here, shared or not; on a shared plan
    # the answer goes up as the asker's supervisor's with the next sync. One
    # asked in the Library is answered there, by the supervisor it was given to.
    if thread["question"] and thread["author"] != plan_docs.PERSON:
        from brindle.pro import shared_docs

        shared = shared_docs.link(db, plan_id)
        remote = db.conn.execute("SELECT remote_id FROM plan_share_threads WHERE plan_id=? AND local_id=?"
                                 " AND remote_id>0", (plan_id, thread_id)).fetchone()
        if shared and remote:
            doc_questions.reply(db, caller, shared["doc_id"], remote["remote_id"], text)
            return thread_id
        raise ServiceError("forbidden", "only the asker's supervisor answers a question", 403)
    rid = plan_docs.comment(db, plan_id, text=text, parent=thread_id, author=plan_docs.SUPERVISOR)
    if thread["question"]:
        db.conn.execute("UPDATE plan_threads SET from_supervisor=1 WHERE id=?", (rid,))
    if thread["question"]:
        doc_questions.sync_soon(db, plan_id)
    return rid


# -- the person decides -----------------------------------------------------------------


def _picks(raw: Any, decisions: list[dict], allowed: dict[str, set[str]] | None = None) -> dict[str, str]:
    """``allowed``: what each decision's pick may name, own answers included (plan_answers.choices)."""
    if raw is None:
        return {}
    by_id = allowed if allowed is not None else {d["id"]: {o["id"] for o in d["options"]} for d in decisions}
    if not isinstance(raw, dict) or any(
            k not in by_id or not isinstance(v, str) or v not in by_id[k] for k, v in raw.items()):
        raise ServiceError("invalid", "a pick names one of this revision's decisions and one of its options", 400)
    return dict(raw)


def anchors(p: dict) -> dict[str, str]:
    """What a comment on revision ``p`` may name, with the title the
    supervisor reads it under: each ``##`` section and, when the plan has
    them, the restated ask, the lede, the split and each decision."""
    lede, parts = (p["lede"], p["sections"]) if "sections" in p else sections(p["markdown"])
    out = {s["id"]: s["title"] for s in parts}
    if p.get("ask"):
        out[ASK] = "What I understood (your restated ask)"
    if lede:
        out[LEDE] = "The overview"
    out.update({DECISION + d["id"]: f"Decision {d['id']} ({d['title']})" for d in p["decisions"]})
    return out


def _comments(raw: Any, section_ids: set[str]) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_COMMENTS:
        raise ServiceError("invalid", f"comments must be a list of at most {MAX_COMMENTS}", 400)
    out = []
    for c in raw:
        if not isinstance(c, dict) or not isinstance(c.get("section"), str) or c["section"] not in section_ids:
            raise ServiceError("invalid", "a comment names one of this revision's sections", 400)
        text = visuals._text(c.get("text"), "a comment", visuals.MAX_NOTE)
        if text:
            out.append({"section": c["section"], "text": text})
    return out


def _feedback(db: DB, p: dict, picks: Any, comments: Any, note: Any) -> tuple[dict, dict, dict, list[dict], str | None]:
    """What the person sends with a verdict on plan ``p``, checked: the section titles, their picks
    (over the ones confirmed on the doc), the own answers those name, their comments and note."""
    from brindle import plan_answers, plan_docs

    titles = anchors(p)
    picks = {**plan_docs.confirmed(db, p), **_picks(picks, p["decisions"], plan_answers.choices(db.conn, p))}
    own = plan_answers.chosen(db.conn, p, picks)     # picks that name an own answer: the verdict quotes its words
    comments = _comments(comments, set(titles))
    note = visuals._text(note, "note", visuals.MAX_NOTE)
    visuals._refuse_secrets([("your note", note), *((f"your comment on {titles[c['section']]}", c["text"])
                                                    for c in comments)])
    return titles, picks, own, comments, note


def _unanswered(c, plan_id: str) -> dict | None:
    """The verdict that sent the plan back before and that nobody acted on. A revision clears the verdict it answers (propose), so one still
    there on an open plan went to a session that stopped (plan_reattach reopened the plan), whether
    or not the send back that reopened it was recorded."""
    row = c.execute("SELECT decision FROM plans WHERE id=? AND state='open'", (plan_id,)).fetchone()
    earlier = json.loads(row["decision"]) if row and row["decision"] else {}
    return earlier if earlier.get("approved") is False else None


def _own_answer(a: dict, teammates: dict[str, str]) -> str:
    """How the supervisor reads a picked own answer: whose, and its words."""
    from brindle.plan_docs import PERSON

    author = a["author"]
    whose = "their own answer" if author == PERSON else \
        f"{teammates.get(author.removeprefix('teammate:'), 'a teammate')}'s own answer"
    return f"{whose}, \"{a['text']}\""


SENT_BACK_BLANK = "sent it back without comments"


def _pick_lines(p: dict, picks: dict, answers: dict, teammates: dict[str, str]) -> list[str]:
    lines = []
    for d in p["decisions"]:
        pick = picks.get(d["id"])
        if pick and d["id"] in answers:
            lines.append(f"Decision {d['id']} ({d['title']}): they chose {_own_answer(answers[d['id']], teammates)}"
                         " over your options.")
        elif pick and pick != d["mine"]:
            label = next(o["label"] for o in d["options"] if o["id"] == pick)
            lines.append(f"Decision {d['id']} ({d['title']}): they chose {pick} ({label}) over yours.")
    return lines


def _verdict_header(plan_id: str, approved: bool) -> str:
    return f"The person {'approved' if approved else 'redirected'} plan {plan_id} "


def _message(p: dict, approved: bool, picks: dict, comments: list[dict], note: str | None, titles: dict,
             doc: list[str] = (), files: list[str] = (), drafting: bool = False, answers: dict | None = None,
             teammates: dict[str, str] | None = None, opening: list[str] = ()) -> str:
    header = f"{_verdict_header(p['id'], approved)}(r{p['rev']})."
    lines = [header, *opening, *_pick_lines(p, picks, answers or {}, teammates or {})]
    for c in comments:
        # A comment sent before can be on a section removed since: its id still says which.
        lines.append(f"On \"{titles.get(c['section'], c['section'])}\": {c['text']}")
    lines.extend(doc)
    if note:
        lines.append(f"Their note: {note}")
    if files:
        lines.append(" ".join(["Attached to their note:", *files]))
    if not approved and lines == [header]:
        lines.append(f"They {SENT_BACK_BLANK}: nothing was written and no pick was changed. Ask them what "
                     "they want changed before you revise it; don't guess.")
    if approved:        # build() says when they start, once it has started them
        lines.append("The tasks you assigned behind the plan start once the person builds this version.")
    elif drafting:
        lines.append(f"It is co-edited in a live draft: read it with read_plan(plan_id=\"{p['id']}\"), then revise "
                     f"that text with propose_plan(plan_id=\"{p['id']}\", base=<the base it gives>); what others "
                     "write meanwhile stays. Nothing starts until they approve.")
    else:
        lines.append(f"Revise it with propose_plan(plan_id=\"{p['id']}\"); nothing starts until they approve.")
    return "\n".join(lines)


def _check_with_library(db: DB, p: dict) -> tuple[str | None, Exception | None]:
    """Before an approval of a shared plan: bring the Library's review state
    up to date. Returns why it couldn't be asked (a key of UNCONFIRMED) and
    the failure itself, both None when it was; when it wasn't the approval is
    refused even with no required reviewers on record: the last answer can't
    say nobody was added since. The Library answering but refusing only the
    plan's text isn't that when the answer asks for no review: there is
    nothing to wait for. A share whose Team plan has ended comes here too:
    only a lapse the server confirms now lets it through, not the one on
    record."""
    if db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone() is None:
        return None, None
    from brindle.pro import shared_docs

    try:
        shared_docs.sync(db, p["id"])
    except Exception as e:  # noqa: BLE001 - whatever stopped it, the review state is unconfirmed
        # refused_text: the rest of the sync went through, review state included (shared_docs._send).
        if getattr(e, "refused_text", False):
            found = _gate(db.conn, p, _candidate(db.conn, p, p["rev"]))
            if found is not None and found["state"] == "ready" and not found["required"]:
                return None, None
        log.info("brindle: couldn't sync plan %s before its approval", p["id"], exc_info=True)
        return shared_docs.why_unconfirmed(db, p["id"], e), e
    return None, None


def _hold_approval(db: DB, p: dict, why: str, was_ready: bool, wanted: dict) -> bool:
    """Record why an approval couldn't be confirmed and, when the confirmation
    is all that failed, the approval itself: the gate read ready when the
    person pressed, nothing but the outage stands in the way, and it is the
    account that shared the plan. Returns whether the approval is held."""
    from brindle import plan_docs
    from brindle.pro import review_policies

    with db.tx() as c:
        row = c.execute("SELECT review, access_refused FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        if row is None:
            return False
        refusal = json.loads(row["review"]).get(review_policies.REFUSED)
        held = (was_ready and why not in (OTHER_ACCOUNT, OTHER_ORG) and row["access_refused"] is None
                and (not refusal or refusal.get("code") == "key_unavailable"))
        c.execute("UPDATE plan_shares SET unconfirmed=?, approve_refused=NULL,"
                  " approve_wanted=COALESCE(?, approve_wanted) WHERE plan_id=?",
                  (why, json.dumps(wanted) if held else None, p["id"]))
    plan_docs._changed(db, p, p["rev"])
    return held


def withdraw_signoffs(c, plan_id: str, why: str, *, rev: int | None = None) -> bool:
    """Invalidate the saved verdict in the same transaction as the edit or cancellation."""
    if c.execute("UPDATE plan_shares SET approve_wanted=NULL, approve_refused=? WHERE plan_id=?"
                 " AND json_extract(approve_wanted,'$.signoffs')=1"
                 " AND (? IS NULL OR json_extract(approve_wanted,'$.rev')=?)", (why, plan_id, rev, rev)).rowcount:
        root = c.execute("SELECT root_id FROM plans WHERE id=?", (plan_id,)).fetchone()[0]
        _queue_message(c, root, why, plan_id=plan_id)
        return True
    return False


def withdraw_on_objection(c, p: dict) -> None:
    if c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND json_extract(approve_wanted,'$.signoffs')=1",
                 (p["id"],)).fetchone():
        found = _gate(c, p, _candidate(c, p, p["rev"]))
        if found and found["state"] == CHANGES:
            withdraw_signoffs(c, p["id"], f"Your held approval was withdrawn. {found['reason']}", rev=p["rev"])


def _drop_held_approval(db: DB, p: dict, why: str, expected: str) -> None:
    from brindle import plan_docs

    with db.tx() as c:
        if not c.execute("UPDATE plan_shares SET approve_wanted=NULL, approve_refused=?"
                         " WHERE plan_id=? AND approve_wanted=?", (why, p["id"], expected)).rowcount:
            return
        if json.loads(expected).get("signoffs"):
            _queue_message(c, p["root_id"], why, plan_id=p["id"])
    plan_docs._changed(db, p, p["rev"])


def settle_held_approval(db: DB, plan_id: str, *, signoffs_only: bool = False) -> None:
    """After a sync the Library answered: apply the Approve it couldn't confirm
    earlier if the gate reads ready for that same revision. If it doesn't, the
    person is told and nothing is approved. While the Team plan's end stands
    there is no gate to read, and the approval keeps waiting."""
    from brindle import approval_sources

    row = db.conn.execute("SELECT approve_wanted FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None or row["approve_wanted"] is None:
        return
    wanted = json.loads(row["approve_wanted"])
    if signoffs_only and not wanted.get("signoffs"):
        return
    p = get(db, plan_id)
    try:
        visuals.require_enabled()
        visuals._unlocked(p["root_id"])
    except ServiceError:        # nothing is decided here for now: a later pass looks again
        return
    found = _gate(db.conn, p, _candidate(db.conn, p, p["rev"]))
    if found is None:
        return
    version = wanted.get("version")
    if version is not None:
        # A frozen version approved: only that version, as it came in here (a new revision or not), is applied.
        wanted["rev"] = p["rev"] if came_in_as(db, p, version) else None
    if wanted["rev"] != p["rev"]:
        what = f"version {version}" if version is not None else f"r{wanted['rev']}"
        _drop_held_approval(db, p, f"Your approval of {what} wasn't applied: the plan has changed since "
                                   "you approved it. Read the new revision and approve again.", row["approve_wanted"])
    elif found["state"] != "ready" and not _awaits_build(db.conn, p, wanted):
        if wanted.get("signoffs") and found["state"] == WAITING:
            return
        _drop_held_approval(db, p, f"Your approval wasn't applied: {found['reason']}", row["approve_wanted"])
    else:
        try:
            # The source the held approval was made with; one held before sources were recorded came
            # from the app's route, the only one that could hold it.
            made_by = approval_sources.Approval(wanted.get("source", approval_sources.APP))
            # It follows the version it was given on, and builds it if the person's Approve was to
            # (one held before builds were their own step was the app's Approve, which built).
            decide(db, plan_id, wanted["rev"], True, wanted["picks"], wanted["comments"], wanted["note"],
                   approval=made_by, attachments=wanted["attachments"], confirmed=True, version=version,
                   expected_hold=row["approve_wanted"], then_build=wanted.get("build", True))
        except ServiceError as e:
            if _awaits_build(db.conn, p, wanted):
                # The approval landed and only its build didn't start: it stays wanted, and the next pass
                # builds (decide goes on to build an approved version).
                log.info("brindle: plan %s is approved but its build didn't start (%s); the next pass tries again",
                         plan_id, e.message)
                return
            _drop_held_approval(db, p, f"Your approval wasn't applied: {e.message}", row["approve_wanted"])


def _awaits_build(c, p: dict, wanted: dict) -> bool:
    """Whether a held approval that builds (``wanted``) has its version approved at plan ``p``'s
    revision, read on ``c``, with only the build still to start."""
    latest = _latest_version(c, p["id"])
    return bool(wanted.get("build", True)) and latest is not None and latest["rev"] == p["rev"] \
        and latest["state"] == V_APPROVED


def _version(version: Any) -> int | None:
    """The live version on screen (``LiveDocState.version.id``), when the app names one."""
    if version is None:
        return None
    if not isinstance(version, int) or isinstance(version, bool):
        raise ServiceError("invalid", "version (the frozen version on screen) is a number", 400)
    return version


def caught_up(db: DB, p: dict, rev: int, version: int | None) -> dict:
    """Plan ``p`` again after a sync with the Library, judged on what the
    person had on screen: revision ``rev`` or, on a live doc, the frozen
    ``version``. A version frozen from the live draft can come in as a new
    revision here only when that sync brings it, after the person read and
    signed it: the head that version came in as is what they read. Anything
    else that moved is a newer revision for them to read (``stale``)."""
    now = get(db, p["id"])
    share = db.conn.execute("SELECT remote_rev FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    if version is not None and share is not None and share["remote_rev"] != version:
        raise ServiceError("stale", f"version {version} isn't the one out for sign-off now; read the plan again",
                           409, rev=now["rev"])
    if now["rev"] == rev or came_in_as(db, now, version):
        return now
    raise ServiceError("stale", f"the plan has a newer revision (r{now['rev']}); read that one", 409, rev=now["rev"])


def came_in_as(db: DB, p: dict, version: int | None) -> bool:
    """Whether plan ``p``'s head is the Library's frozen ``version`` as it came in here."""
    return version is not None and _is_version(db.conn, p["id"], p["rev"], version) is True


def _is_version(c, plan_id: str, rev: int, version: int) -> bool | None:
    """Whether revision ``rev`` is the Library's ``version`` here, read on
    connection ``c``; None for a plan that isn't shared (it has no versions)."""
    share = c.execute("SELECT remote_rev, local_rev FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    return None if share is None else share["remote_rev"] == version and share["local_rev"] == rev


def withdraw_approval(db: DB, plan_id: str, rev: int) -> dict:
    from brindle import plan_docs

    visuals.require_enabled()
    p = get(db, plan_id)
    visuals._unlocked(p["root_id"])
    with db.tx() as c:
        if not c.execute("SELECT 1 FROM plans WHERE id=? AND state='open' AND rev=?",
                         (plan_id, rev)).fetchone():
            raise ServiceError("stale", "Read the current plan before withdrawing approval.", 409)
        c.execute("UPDATE plan_shares SET approve_wanted=NULL WHERE plan_id=? AND"
                  " json_extract(approve_wanted,'$.rev')=? AND json_extract(approve_wanted,'$.signoffs')=1",
                  (plan_id, rev))
    plan_docs._changed(db, p, p["rev"])
    return get(db, plan_id)


class ApprovalReply:
    """Hold a committed approval's work until the response write settles.

    The verdict transaction publishes the lease to other processes. The file
    lock expires when its owner dies, so a crash cannot keep approved work
    held. The transport calls finish on either outcome of the response write.
    """

    def __init__(self) -> None:
        self._finish: Callable[[], None] | None = None

    @property
    def held(self) -> bool:
        return self._finish is not None

    def hold(self, db: DB, plan_id: str, root_id: str) -> None:
        # Others open it by name, which Windows refuses for a delete-on-close file:
        # _finish_approval_reply removes it.
        lease = NamedTemporaryFile(dir=Path(db.path).parent, prefix="plan-reply-", delete=False)
        self._finish = partial(_finish_approval_reply, db.path, plan_id, root_id, lease)
        filelock.acquire(lease)
        # A daemon that died before its reply left its row, which holds nothing by now.
        db.conn.execute("INSERT OR REPLACE INTO plan_reply_holds (plan_id, lease) VALUES (?,?)", (plan_id, lease.name))

    def finish(self) -> None:
        if self._finish is not None:
            finish, self._finish = self._finish, None
            finish()


def _finish_approval_reply(db_path: str, plan_id: str, root_id: str, lease: IO[bytes]) -> None:
    from brindle import spawn

    try:
        with lease, spawn.after_response():
            db = DB(db_path)
            with closing(db.conn):
                released = db.conn.execute("DELETE FROM plan_reply_holds WHERE plan_id=? AND lease=?",
                                           (plan_id, lease.name)).rowcount
                if released:
                    _dispatch_approved_tasks(db, root_id)
    finally:
        # After the close: Windows removes no open file. Someone looking at it
        # right then keeps it there; it is unlocked, so it holds nothing.
        with suppress(OSError):
            Path(lease.name).unlink(missing_ok=True)


def decide(db: DB, plan_id: str, rev: Any, approved: bool, picks: Any = None, comments: Any = None,
           note: Any = None, *, approval: Any, attachments: Any = None, confirmed: bool = False,
           version: Any = None, on_screen_version: Any = NOT_SAID, expected_hold: str | None = None,
           reply: ApprovalReply | None = None, then_build: bool = False,
           library_ready_rev: int | None = None) -> dict:
    """The person's verdict on the revision on their screen (``rev``, with the plan version
    it showed in ``on_screen_version``):
    approve, or redirect with their picks and per-section comments. Only a
    verdict an approval source vouches for (brindle.approval_sources) is
    taken: ``approval``, as the trusted caller that received it states it
    (the daemon's guarded route hands ``PERSON_IN_APP``). Anyone else,
    ``approval`` None, is refused.

    One transaction makes the verdict: an approval's version (the version on
    screen goes ``approved``; a draft is asked and approved in one step, as
    version N), a redirect's plan state (each claimed only once, so a second
    click is refused instead of delivered twice), the visual's answer, a
    redirect's grant of the one revision it asks for, and the message to the
    supervisor, queued in its inbox. It all lands or none of it does: there is
    no half-decided state to recover from. Pushing the message to the
    supervisor's terminal comes after, and failing that loses nothing: it
    stays queued for its next turn. Approving releases nothing: the plan's
    queued tasks wait for :func:`build`, the person's own action, which
    ``build`` runs right after the approval (the app's one Approve button,
    each step recorded on its own); a held approval keeps that wish. HTTP
    handlers supply ``reply`` so the build commits with a hold that lasts
    through the response write.

    The verdict starts from the decisions the person confirmed on the doc
    (``picks`` given here win), and carries what they wrote on it that the
    supervisor hasn't had (brindle.plan_docs.pending) and the files
    ``attachments`` put on their note.

    ``library_ready_rev`` is the confirmed Library revision taken from the board. If its
    text matches the local draft, approve it without asking its reviewers again.

    If the Library can't confirm the review the approval is refused
    (``gate_unverified``, with a typed ``reason``), and held for
    :func:`settle_held_approval`, whose call passes ``confirmed``: it has just
    heard from the Library, and the gate is still read in the verdict's own
    transaction. Once the Library has answered, the verdict is on the plan as
    that answer left it (:func:`caught_up`): on a live doc, ``version`` (the
    frozen version on screen) approves the revision it came in as. A plan sent back before
    that nobody revised since (:func:`_unanswered`) keeps that feedback beside this verdict's."""
    from brindle import (
        agents,
        approval_sources,
        inbox_team,
        plan_answers,
        plan_docs,
        plan_followup,
        plan_revision_requests,
    )

    visuals.require_enabled()
    if not isinstance(approval, approval_sources.Approval):
        approval = None
    if not approval_sources.may_release(approval_sources.Release(plan_id, approval)):
        raise ServiceError("forbidden", "only the person approves or redirects a plan, from the app", 403)
    sender_id = PERSON_SENDER if approval_sources.from_person(approval) else None
    p = get(db, plan_id)
    visuals._unlocked(p["root_id"])
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    version = _version(version)
    if came_in_as(db, p, version):
        rev = p["rev"]          # an earlier sync brought the version on screen in: it is this revision
    if rev != p["rev"]:
        raise ServiceError("stale", f"the plan has a newer revision (r{p['rev']}); read that one", 409, rev=p["rev"])
    if p["state"] == WRITING:
        raise ServiceError("writing", "the supervisor is still writing this plan", 409)
    if p["state"] != "open":
        raise ServiceError("decided", "this revision is already decided", 409)
    _check_version_on_screen(db.conn, p, on_screen_version)     # before the sync below, which can record a freeze
    if approved and then_build:
        latest = _latest_version(db.conn, p["id"])
        if latest is not None and latest["rev"] == rev and latest["state"] == V_APPROVED:
            # Approved before, but its build never started (the daemon stopped between the two, or the
            # gate shut then): this Approve goes on to build it, never refused as already decided.
            build(db, p["id"], latest["version"], approval=approval, reply=reply, expected_hold=expected_hold)
            return get(db, p["id"])
    _refuse_decided_version(db.conn, p, rev)
    if approved and version is None:
        doc_templates.require(db, p["id"], doc_templates.SIGN_OFF, plan_docs.current(db, p)["sections"])
    unconfirmed, failure, was_ready = None, None, False
    if approved and not confirmed:
        # What the person pressed Approve on, before asking can change it: the version on screen, or the
        # version a draft becomes once approved.
        before = _gate(db.conn, p, _candidate(db.conn, p, rev))
        if before and before["approval_held"]:
            return p
        was_ready = before is not None and before["state"] == "ready"
        unconfirmed, failure = _check_with_library(db, p)
        if unconfirmed is None:
            # The sync may have brought in the version on screen as a new revision: judge that one.
            p = caught_up(db, p, rev, version)
            rev = p["rev"]
    if (approved and version is None and library_ready_rev is None and unconfirmed is None
            and _draft_open(p, db.latest_plan_version(p["id"]))
            and db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone() is not None):
        # A shared draft is quiet: approving it asks for approval first (its own recorded step), which
        # asks its reviewers; the approval is then of that version, gated on their sign-offs. Asked after
        # the sync above, so a freeze the Library already holds is that version, never a second one.
        asked = ask_for_approval(db, p["id"], rev, approval=approval)["rev"]
        p = get(db, plan_id)
        if asked != rev:
            raise ServiceError("stale", f"version came in as r{asked}; read that one", 409, rev=asked)
    if approved and version is not None and unconfirmed is None:
        # A frozen version is approved as its own text, as it came in here, never the draft's cached one.
        doc_templates.require(db, p["id"], doc_templates.SIGN_OFF, plan_docs.revision(db, p["id"])["sections"])
    titles, picks, own, comments, note = _feedback(db, p, picks, comments, note)
    if unconfirmed is not None:
        held = _hold_approval(db, p, unconfirmed, was_ready, {"rev": rev, "version": version, "picks": picks,
                                                              "comments": comments, "note": note,
                                                              "attachments": attachments,
                                                              "source": approval.source, "build": then_build})
        from brindle.pro import analysis_docs

        message, facts = UNCONFIRMED[unconfirmed], {}
        if isinstance(failure, analysis_docs.Refused):
            facts = {"refusal": failure.facts}
            if failure.firewall_message:
                message = f"{message} Cause: {failure.firewall_message}."
        raise ServiceError("gate_unverified", message, 503, reason=unconfirmed, approval_held=held, **facts)
    files = plan_docs._attachments(db, p, attachments)
    at = time.time()
    verdict = {"approved": bool(approved), "picks": picks, "comments": comments, "note": note, "at": at, "rev": rev,
               "attachments": [f["name"] for f in files], "files": plan_docs._file_paths(db, p, files),
               "answers": {d: a["text"] for d, a in own.items()}}
    record = json.dumps(verdict)
    answer = json.dumps({"option": "approve" if approved else "redirect", "note": note, "at": at, "rev": rev})
    state = "approved" if approved else "redirected"
    drafting = not approved and plan_docs.draft(db, p) is not None
    held_for_signoffs = False
    earlier = None          # what it was sent back with before, still to be acted on
    accepted: list[str] = []        # what the message says of the builder's own request to revise, if this answers it
    own_note = note         # this verdict's own, without what an earlier one said
    approves = None         # the version this approval approves
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        if approved:
            # In the verdict's own transaction: a sync landing a new reviewer can't slip in between.
            approves = _candidate(c, p, rev)
            shut = _gate(c, p, approves)
            if library_ready_rev is not None:
                _check_version_on_screen(c, p, on_screen_version)
                if (shut is None or shut["state"] != "ready"
                        or not c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND local_rev=? AND remote_rev=?",
                                         (plan_id, rev, library_ready_rev)).fetchone()
                        or approves.get("library_rev") not in (None, library_ready_rev)):
                    raise ServiceError("gate_closed", "The current Library revision isn't ready to build.", 409)
            if expected_hold and shut is None:
                raise ServiceError("gate_unverified", "The review gate is unavailable.", 409)
            # A frozen version is approved only while it is still this revision here: a share
            # dropped since (no versions any more) or moved on is a plan to read again.
            if version is not None and _is_version(c, p["id"], rev, version) is not True:
                raise ServiceError("stale", f"version {version} isn't the one out for sign-off now; read the plan "
                                   "again", 409, rev=rev)
            if expected_hold is not None and not c.execute(
                    "SELECT 1 FROM plan_shares WHERE plan_id=? AND approve_wanted=?", (plan_id, expected_hold)).fetchone():
                raise ServiceError("withdrawn", "The held approval has changed.", 409)
            if shut and shut["can_hold_approval"] and not confirmed and all(d["id"] in picks for d in p["decisions"]):
                wanted = dict(signoffs=True, source=approval.source, rev=rev, version=version, picks=picks, comments=comments,
                              note=note, attachments=attachments, at=at, build=then_build)
                if not c.execute("UPDATE plan_shares SET approve_wanted=COALESCE(approve_wanted,?), approve_refused=NULL"
                                 " WHERE plan_id=? AND EXISTS (SELECT 1 FROM plans WHERE id=? AND rev=? AND state='open')",
                                 (json.dumps(wanted), plan_id, plan_id, rev)).rowcount:
                    raise ServiceError("stale", "Read the current revision before approving.", 409)
                held_for_signoffs = True
            elif shut is not None and shut["state"] in GATE_SHUT:
                raise ServiceError("gate_closed", shut["reason"], 409)
        if held_for_signoffs:
            claimed = False
        elif approved:
            # Approving only approves: the plan stays open, holding its work until the person builds.
            claimed = c.execute("SELECT 1 FROM plans WHERE id=? AND rev=? AND state='open'",
                                (p["id"], rev)).fetchone() is not None and _approve_in(c, db, p, approves, at, version)
            if claimed:
                c.execute("UPDATE plans SET decision=?, updated_at=? WHERE id=?", (record, at, p["id"]))
                from brindle import plan_ownership

                plan_ownership.cast_picks(c, p, picks, rev, at)     # a shared plan's picks reach the Library (F1)
        else:
            # Again, under this write: a request withdrawn since the check above leaves a shared plan's rev as it was.
            _check_version_on_screen(c, p, on_screen_version)
            earlier = _unanswered(c, p["id"])
            if earlier:
                allowed = plan_answers.choices(c, p)
                picks = {**{d: o for d, o in earlier["picks"].items() if o in allowed.get(d, ())}, **picks}
                own = plan_answers.chosen(c, p, picks)
                files = [*plan_docs._attachments_again(db, p, earlier.get("files", [])), *files]
                verdict |= {"picks": picks, "answers": {d: a["text"] for d, a in own.items()},
                            "comments": [*earlier["comments"], *comments],
                            "note": "\n\n".join(n for n in (earlier["note"], note) if n) or None,
                            "attachments": [*earlier.get("attachments", []), *verdict["attachments"]],
                            "files": plan_docs._file_paths(db, p, files)}
                record = json.dumps(verdict)
                comments, note = verdict["comments"], verdict["note"]
            claimed = c.execute(
                "UPDATE plans SET state=?, decision=?, updated_at=? WHERE id=? AND rev=? AND state='open'"
                " AND NOT EXISTS (SELECT 1 FROM plan_versions WHERE plan_id=? AND rev=? AND state<>?)",
                (state, record, at, p["id"], rev, p["id"], rev, V_ASKING)).rowcount == 1
            if claimed:
                accepted = plan_revision_requests.finish(c, p["id"], own_note)
        if claimed:
            # Comments don't advance the revision. Read them under the same write lock
            # that marks them sent and queues the supervisor's message.
            doc, doc_record, threads = plan_docs.pending(db, p, again=earlier["rev"] if earlier else None)
            if earlier:
                doc.insert(0, "They sent it back before, and it wasn't revised. All they asked for, then and now, "
                              "is here.")
                if "files" in earlier:      # else recorded before files were kept: only its message names them
                    plan_followup.drop_unread(c, p["id"])
            if not approved and not doc and not comments and not note:
                # Questions take a separate delivery path. A redirect can follow the
                # question immediately, before its background delivery has finished.
                questions = c.execute(
                    "SELECT DISTINCT COALESCE(q.parent_id,q.id) AS thread FROM plan_threads q"
                    " JOIN plan_threads t ON t.id=COALESCE(q.parent_id,q.id)"
                    " WHERE q.plan_id=? AND q.rev=? AND q.question=1 AND t.status='open' ORDER BY thread",
                    (p["id"], rev),
                ).fetchall()
                if questions:
                    refs = ", ".join(f"#{row['thread']}" for row in questions)
                    doc.append(f"Questions on {refs} are handled separately. Ask what to change if unclear.")
            text = _message(p, approved, picks, comments, note, titles, doc, [f["ref"] for f in files],
                            drafting=drafting, answers=own, teammates=plan_docs.teammate_names(db, p["id"]),
                            opening=accepted)
            plan_docs.record_event(c, p["id"], f"verdict:{rev}", "sign_off" if approved else "changes",
                                   plan_docs.PERSON, at, rev=rev)
            plan_docs.mark_sent(c, threads, rev)
            # A held approval that builds stays wanted until build() has started: if the build fails or
            # the daemon stops first, the next pass (settle_held_approval) builds the approved version.
            c.execute("UPDATE plan_shares SET unconfirmed=NULL, approve_refused=NULL,"
                      " approve_wanted=CASE WHEN ? THEN approve_wanted END WHERE plan_id=?",
                      (approved and then_build and expected_hold is not None, p["id"]))
            c.execute("UPDATE visuals SET answer=?, read_rev=MAX(read_rev, rev) WHERE id=?", (answer, p["id"]))
            # The Inbox card's own revision: the plan's counts the person's edits too.
            card_rev = c.execute("SELECT rev FROM visuals WHERE id=?", (p["id"],)).fetchone()["rev"]
            if not approved:
                inbox_team.remember_handled_changes(c, p["id"])
            queued = _queue_message(c, p["root_id"], text, plan_id=p["id"], sender_id=sender_id)
    if held_for_signoffs:
        plan_docs._changed(db, p, rev)
        return get(db, plan_id)
    if not claimed:
        now = _row(db, p["id"])
        if now["rev"] != rev:
            raise ServiceError("stale", f"the plan has a newer revision (r{now['rev']}); read that one", 409,
                               rev=now["rev"])
        raise ServiceError("decided", "this revision is already decided", 409)
    bus.publish_agent(db, "message.queued", p["root_id"], message_id=queued, sender_id=sender_id)
    try:
        agents.flush(db, p["root_id"])
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
        log.warning("brindle: couldn't push plan %s's verdict to %s now; it stays queued", p["id"], p["root_id"],
                    exc_info=True)
    bus.publish(db, "visual.answered", repo_root=p["visual"]["repo_root"], root_id=p["root_id"], visual=p["id"],
                rev=rev, visual_rev=card_rev, option=state)
    if accepted:
        plan_revision_requests.finished(db, p["id"])
    if approved:
        # A plan has one Library entry: a shared plan's is its document, and so is an unshared one's
        # with the Library on brindle's servers, where the next pass saves the approved version to it.
        # Elsewhere (on this Mac, no Library) the approval record is kept here, as it always was.
        from brindle.pro import shared_docs

        if gate(db, p) is None and not shared_docs.saves_approval(db, p["id"]):
            _to_library(p, picks, comments, note, titles, doc_record, answers=own)
        if then_build:
            build(db, p["id"], approves["version"], approval=approval, reply=reply)
    return get(db, p["id"])


def _dispatch_approved_tasks(db: DB, root_id: str) -> None:
    """Give the session's pending tasks to the regular detached start helper."""
    from brindle import tasks

    pending = db.conn.execute(
        _SESSION_CALLERS +
        "SELECT t.id FROM tasks t WHERE t.state='pending' AND t.caller_id IN (SELECT id FROM callers)"
        f" AND NOT {_CANCELLED_HOLD} ORDER BY t.created_at",
        (root_id,),
    ).fetchall()
    for task in pending:
        try:
            tasks.start_in_background(task["id"])
        except Exception:  # noqa: BLE001 - dispatch can be recovered by the queue sweep
            log.exception("brindle: couldn't schedule task %s after plan approval", task["id"])


def cancel(db: DB, plan_id: str, rev: Any, *, person: bool, caller: Agent | None = None) -> dict:
    """Close a writing, open or redirected plan as cancelled, approving nothing: the
    person's Cancel (``person``, with the revision on screen as ``rev``), or the
    session's supervisor withdrawing its own (``caller``; ``rev`` optional).
    Whatever the review state, a shared plan's share is dropped
    (shared_docs.drop_share), so its Library doc is unshared at the next pass
    that reaches the Library. It is never sent to the Library (_to_library).

    The tasks it held stay queued, each marked with the plan
    (plan_cancel_holds): they neither start nor get dropped until the
    supervisor decides each one, with start_now or cancel_task. One message
    to the supervisor names them."""
    from brindle import plan_docs

    visuals.require_enabled()
    p = get(db, plan_id)
    if person:
        visuals._unlocked(p["root_id"])
        if not isinstance(rev, int) or isinstance(rev, bool):
            raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    elif caller is None or caller.id != p["root_id"]:
        raise ServiceError("forbidden", "only the session's supervisor withdraws its plan", 403)
    if rev is not None and rev != p["rev"]:
        raise ServiceError("stale", f"the plan has a newer revision (r{p['rev']}); read that one", 409, rev=p["rev"])
    if p["state"] not in HOLDING:
        raise ServiceError("decided", "this plan is already decided", 409)
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        queued = close_cancelled(c, p, person)
    return announce_cancelled(db, p, queued, person)


def close_cancelled(c, p: dict, person: bool) -> int:
    """:func:`cancel`'s writes, in the caller's write transaction: a cancel typed in chat closes its
    draft in the one that saves the message. Returns the message for :func:`announce_cancelled`."""
    from brindle.pro import shared_docs

    root = p["root_id"]
    at = time.time()
    held = _hold_for_supervisor(c, root, p["id"], at)
    if not c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=? AND rev=?"
                     " AND state IN ('writing','open','redirected')",
                     (CANCELLED, at, p["id"], p["rev"])).rowcount:
        raise ServiceError("decided", "this plan is already decided", 409)
    if p["state"] == WRITING:
        # An outstanding offer would otherwise hold work again once the draft closes. Not a Yes
        # whose own draft hasn't opened: this cancel is of another.
        c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND (offer LIKE ? OR offer=?)"
                  " AND NOT EXISTS (SELECT 1 FROM visual_plan_asks WHERE root_id=? AND used=0 AND offer=1)",
                  (OFFER_DISMISSED, root, OFFER_OPEN + "%", OFFER_ACCEPTED, root))
    row = c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    if row is not None:
        notice = "Your held approval was withdrawn because the plan was cancelled."
        if withdraw_signoffs(c, p["id"], notice):
            c.execute("UPDATE plans SET approval_notice=? WHERE id=?", (notice, p["id"]))
        if row["doc_id"] is not None:
            from brindle.service.inbox import withdrawn_plan_changes_key

            c.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)",
                      (withdrawn_plan_changes_key(row["owner"], row["doc_id"]),))
        shared_docs.drop_share(c, row)
    return _queue_message(c, root, _cancelled_message(p, held, person), plan_id=p["id"],
                          sender_id=PERSON_SENDER if person else None)


def announce_cancelled(db: DB, p: dict, queued: int, person: bool) -> dict:
    """After the transaction that cancelled ``p``."""
    from brindle import plan_docs

    push_queued(db, p["root_id"], queued, sender_id=PERSON_SENDER if person else None)
    p = get(db, p["id"])
    plan_docs._changed(db, p, p["rev"])
    return p


def _hold_for_supervisor(c, root: str, plan_id: str, at: float) -> list[Row]:
    """Mark session ``root``'s queued tasks that are plan ``plan_id``'s own
    work (tasks.plan_work) as held behind the plan's end (plan_cancel_holds),
    or behind its being as built with nothing to build (hold_unbuildable),
    for the supervisor to decide each one (start_now or cancel_task); returns
    them. Call it in the write transaction that ends the plan, before its
    state changes: a task queued by an assign whose reply is still going out
    (unanswered) is held too, and nothing committed after this read can slip
    past. The plan holds what is linked to it. While the queue waits behind another
    open plan, the rest goes on waiting there; else an open plan holds all of it, and
    one past that (building, say) the work linked to no plan."""
    from brindle import tasks

    waits = c.execute("SELECT state FROM plans WHERE id=?", (plan_id,)).fetchone()["state"] in HOLDING
    held = c.execute(
        _SESSION_CALLERS +
        "SELECT t.id, t.branch, t.task_text FROM tasks t"
        " WHERE t.state IN ('pending', ?) AND t.caller_id IN (SELECT id FROM callers)"
        f" AND {_PLAN_WORK} AND (EXISTS (SELECT 1 FROM {_PLAN_LINKS} WHERE task_id=t.id AND plan_id=?)"
        f" OR ((? OR NOT EXISTS (SELECT 1 FROM {_PLAN_LINKS} WHERE task_id=t.id)) AND NOT EXISTS"
        f" (SELECT 1 FROM plans WHERE root_id=? AND id<>? AND state IN ({','.join('?' * len(HOLDING))}))))"
        " ORDER BY t.state, t.created_at",
        (root, tasks.UNANSWERED, plan_id, plan_id, waits, root, plan_id, *HOLDING),
    ).fetchall()
    c.executemany("INSERT OR REPLACE INTO plan_cancel_holds (task_id, plan_id, created_at) VALUES (?,?,?)",
                  [(t["id"], plan_id, at) for t in held])
    return held


def _cancelled_message(p: dict, held: list[Row], person: bool | None) -> str:
    """What the supervisor is told when plan ``p`` ends unapproved: the
    person's cancel (``person``), its own withdrawal, or (None) its session
    being closed."""
    lead = {True: "The person cancelled", False: "You withdrew", None: "Your session was closed with"}[person]
    lines = [f"{lead} plan {p['id']} (r{p['rev']}): it is closed, "
             "nothing was approved, and it won't go to the Library."]
    return "\n".join([*lines, *(_held_lines(held) if held else ["It held no queued tasks."])])


def _held_lines(held: list[Row]) -> list[str]:
    """The tasks _hold_for_supervisor marked, for the supervisor to decide."""
    lines = [f"{len(held)} task(s) it held stay queued: none starts or is dropped on its own. Decide each one: "
             "start_now(task_id) starts it, cancel_task(task_id) gives it up."]
    for t in held:
        brief = next((ln.strip() for ln in t["task_text"].splitlines() if ln.strip()), "")[:120]
        lines.append(f"- {t['id']} (branch {t['branch'] or 'none'}): {brief}")
    return lines


def hold_unbuildable(c, p: dict, at: float) -> int | None:
    """In the write transaction that leaves plan ``p`` as built with no build ever started, before
    its state changes: there is nothing to build, so none of its queued work waits for one or is
    released. It is held as a cancelled plan's is (_hold_for_supervisor). Returns the id of the
    message naming it for push_queued, or None when there was none."""
    held = _hold_for_supervisor(c, p["root_id"], p["id"], at)
    if not held:
        return None
    lead = f"Plan {p['id']} is as the code has it, so nothing will be built from it."
    return _queue_message(c, p["root_id"], "\n".join([lead, *_held_lines(held)]), plan_id=p["id"])


def push_queued(db: DB, root_id: str, queued: int, *, sender_id: str | None = None) -> None:
    """After the transaction that queued message ``queued`` for a session about its held work."""
    from brindle import agents

    bus.publish_agent(db, "message.queued", root_id, message_id=queued, sender_id=sender_id)
    try:
        agents.flush(db, root_id)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
        log.warning("brindle: couldn't push message %s to %s now; it stays queued", queued, root_id, exc_info=True)
    bus.publish_agent(db, "autopilot.goal", root_id)


def _record(p: dict, picks: dict, comments: list[dict], note: str | None, titles: dict,
            doc: list[str] = (), answers: dict | None = None) -> str:
    """The approved revision with what the person decided under it."""
    out = [p["markdown"].rstrip(), "", f"## What the person approved (r{p['rev']})", ""]
    for d in p["decisions"]:
        pick = picks.get(d["id"]) or d["mine"]
        label = next((o["label"] for o in d["options"] if o["id"] == pick), pick)
        if (answers or {}).get(d["id"]):
            label = f"Own answer: \"{answers[d['id']]['text']}\""
        out.append(f"- Decision {d['id']} ({d['title']}): {label}")
    for s in p["split"] or []:
        out.append(f"- Worker {s['id']}: {s['title']}")
        if s.get("after"):
            out.append(f"  - after: {', '.join(s['after'])}")
        if s.get("files"):
            out.append(f"  - files: {', '.join(s['files'])}")
        if s.get("test"):
            out.append(f"  - finish line (test): {s['test']}")
    out += [f"- On \"{titles[c['section']]}\": {c['text']}" for c in comments]
    out += [f"- {line}" for line in doc]
    if note:
        out.append(f"- Their note: {note}")
    return "\n".join(out) + "\n"


def _to_library(p: dict, picks: dict, comments: list[dict], note: str | None, titles: dict,
                doc: list[str] = (), answers: dict | None = None) -> None:
    """Store the approved plan in the person's plan library, on brindle's
    servers or on this Mac (Settings › Library location). Entitlement, the
    location and the network are the uploader's to judge; nothing here
    blocks or fails an approval."""
    try:
        from brindle.pro import analysis_docs

        md = _record(p, picks, comments, note, titles, doc, answers)
        doc = analysis_docs.Doc(files=[{"name": f"plan-{p['id']}.md", "md": md}],
                                source={"kind": "goal", "ref": p["id"], "session": p["root_id"]}, plan=True)
        analysis_docs.on_merged(p["visual"]["repo_root"], [doc])
    except Exception:  # noqa: BLE001 - the approval stands
        log.info("brindle: plan %s not queued for the library", p["id"], exc_info=True)


# -- the offer to plan first ------------------------------------------------------------


def answer_offer(db: DB, root_id: str, offer_id: Any, accept: bool) -> None:
    """The person's answer to brindle's offer to plan session ``root_id``'s goal
    first: ``offer_id``, the offer on their screen, so an answer to an older
    goal's offer never settles a newer one. One transaction settles it, and
    on Yes grants the one planning doc it asks for, and queues the message
    telling the supervisor. Yes then opens its draft (:func:`begin`) and keeps the tasks behind the offer queued until
    the plan is approved; No releases them."""
    from brindle import agents, tasks

    if not isinstance(offer_id, str) or not offer_id:
        raise ServiceError("invalid", "offer (the offer on screen) is required", 400)
    told = OFFER_YES + doc_templates.planning_brief() if accept else OFFER_NO   # read before the transaction
    answered_at = visual_offers.wall_clock()
    with db.tx() as c:
        claimed = c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND offer=?",
                            (OFFER_ACCEPTED if accept else OFFER_DISMISSED, root_id,
                             OFFER_OPEN + offer_id)).rowcount == 1
        if claimed:
            if accept:      # commits with the answer: a restart before the draft opens strands nothing
                visual_offers._add_ask(c, root_id, answered_at, offer=True)
            queued = _queue_message(c, root_id, told, plan_id=None, sender_id=PERSON_SENDER)
    if not claimed:
        raise ServiceError("stale", "this offer is no longer open", 409)
    if accept:
        begin(db, root_id, asked_at=answered_at)     # the plan is ready for the person's screen now
    bus.publish_agent(db, "autopilot.goal", root_id)
    bus.publish_agent(db, "message.queued", root_id, message_id=queued, sender_id=PERSON_SENDER)
    try:
        agents.flush(db, root_id)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
        log.warning("brindle: couldn't push the plan offer's answer to %s now; it stays queued", root_id,
                    exc_info=True)
    if not accept:
        tasks.on_resumed(db, root_id, why="the person's choice not to plan first")


# -- drafts and versions (docs/design/plan-versions.md) ---------------------------------
# A plan is a Draft (quiet: no reviewer is told, no gate) until the person asks for approval,
# which freezes the draft as Version N (plan_versions). Approval is per version and never
# carries to a later one. Build is the person's action, on the latest version only. A new
# draft started while version N builds pauses it until the person builds version N+1 or
# discards the draft. Each stub below is one worker's region (see the design doc).

# A version's state (plan_versions.state).
V_ASKING, V_APPROVED, V_BUILDING, V_PAUSED, V_ARCHIVED = "asking", "approved", "building", "paused", "archived"
# Nothing sets it automatically: a version whose cards are all merged, or whose goal's audit
# approved, stays ``building``. Only marking it shipped does (plan_ownership.ship, which keeps
# shipped_at beside it); a shared plan's version follows the Library's mark (plan_ownership.follow_mark).
V_SHIPPED = "shipped"
# The plan's phase as the reader, the Inbox and the Library show it (phase()).
P_DRAFT, P_ASKING, P_APPROVED, P_BUILDING, P_PAUSED = "draft", "asking", "approved", "building", "paused"
P_SHIPPED = "shipped"


def phase(db: DB, plan_id: str) -> str:
    """Plan ``plan_id``'s phase: ``draft`` while a draft is open and no version builds,
    ``paused`` while a draft is open and version N is paused under it, else the latest
    version's state (``asking``, ``approved``, ``building`` or ``shipped``)."""
    p = _row(db, plan_id)
    return phase_of(p, db.plan_versions(plan_id))


def phase_of(p: dict, versions: list[dict]) -> str:
    """phase() for a caller that already holds the plan's row and its versions."""
    latest = versions[-1] if versions else None
    if _draft_open(p, latest):
        states = {v["state"] for v in versions}
        if V_PAUSED in states:
            return P_PAUSED
        if V_BUILDING not in states:
            return P_DRAFT
    return latest["state"]


def _draft_open(p: dict, latest: dict | None) -> bool:
    """Whether plan ``p``'s current revision is a draft: no version yet, or not the latest one's."""
    return latest is None or latest["rev"] != p["rev"]


def is_quiet(db: DB, plan_id: str) -> bool:
    """True while the plan's current revision is a draft: no reviewer notification is
    sent for it (shared_docs.ask_to_sign, review requests) and no build gate applies
    (gate() answers None for a draft). Asking for approval ends the quiet."""
    p = _row(db, plan_id)
    return _draft_open(p, db.latest_plan_version(p["id"]))


def ask_for_approval(db: DB, plan_id: str, rev: Any, *, approval: Any = None, asked_by: str = "person",
                     now: float | None = None) -> dict:
    """"Ask for approval" on the draft at ``rev`` (the revision on screen): freeze it as
    Version N in state ``asking``, close the draft, and only now ask the
    reviewers (a shared plan's Library freeze, POST /design/freeze). Refused (``stale``)
    when ``rev`` isn't the draft's newest revision, and (``no_draft``) when no draft is open.
    Returns ``{"version": N, "rev": rev}``; for a live draft ``rev`` is the revision the
    frozen text came in as here.

    ``asked_by``: the person (plan_docs.PERSON), whose ask needs a trusted ``approval``
    source, or the session's supervisor (plan_docs.SUPERVISOR), whose ask takes none: asking
    releases nothing, and approving and building stay the person's (may_release). The
    version records who asked."""
    from brindle import plan_docs

    visuals.require_enabled()
    if asked_by == plan_docs.SUPERVISOR:
        if approval is not None:
            raise ServiceError("invalid", "the supervisor's ask for approval takes no approval source", 400)
    elif asked_by == plan_docs.PERSON:
        _person_only(plan_id, approval, "asks for approval of a plan")
    else:
        raise ServiceError("invalid", "approval is asked for by the person or the supervisor", 400)
    p = _row(db, plan_id)
    visuals._unlocked(p["root_id"])
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]):
        p = _row(db, p["id"])
        _check_draft(db, p, rev)            # before the Library is asked anything
        rev, library_rev = _library_ask(db, p, rev, at)
        version, inserted = _record_ask(db, p["id"], rev, library_rev, asked_by, at)
        if inserted:
            # The quiet is over: ask the reviewers named on the draft.
            from brindle.pro import shared_docs

            shared_docs.try_send_wanted_reviewers(db, p["id"])
    if inserted:
        bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=rev)
    return {"version": version, "rev": rev}


def _record_ask(db: DB, plan_id: str, rev: int, library_rev: int | None, asked_by: str,
                at: float) -> tuple[int, bool]:
    from brindle import plan_docs

    with db.tx() as c:
        landed = None if library_rev is None else c.execute(
            "SELECT version FROM plan_versions WHERE plan_id=? AND library_rev=? AND rev=?",
            (plan_id, library_rev, rev)).fetchone()
        if landed is not None:
            # The sync after the Library's freeze recorded this ask already (record_library_freeze).
            return landed["version"], False
        # Read again under the write lock: a revision or another ask may have landed meanwhile.
        _check_draft(db, _row(db, plan_id), rev)
        version = _next_version(c, plan_id, library_rev)
        plan_docs.keep(c, plan_docs.revision(db, plan_id))      # a version points at a stored revision
        _insert_ask(c, plan_id, version, rev, asked_by, at, library_rev)
        return version, True


def _insert_ask(c, plan_id: str, version: int, rev: int, asked_by: str, at: float,
                library_rev: int | None) -> None:
    # Asking ends the feedback nobody acted on; an approval given before stays on record.
    c.execute("UPDATE plans SET state='open', updated_at=MAX(updated_at, ?), decision=CASE WHEN json_extract(decision, '$.approved')"
              " THEN decision END WHERE id=? AND state IN ('open','redirected')", (at, plan_id))
    c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
              " VALUES (?,?,?,?,?,?,?)", (plan_id, version, rev, V_ASKING, asked_by, at, library_rev))
    _retire_asks(c, plan_id, version, at)
    # The draft is this version now: who was named on it is its to ask, nothing to discard.
    c.execute("UPDATE plan_shares SET reviewers_at_draft=NULL WHERE plan_id=?", (plan_id,))


def withdraw_ask(db: DB, plan_id: str, version: Any, *, by: str) -> dict:
    """Return the latest unapproved request to draft, after withdrawing shared sign-offs at the Library."""
    from brindle import plan_docs
    from brindle.pro import live_docs, shared_docs

    visuals.require_enabled()
    if by not in (plan_docs.PERSON, plan_docs.SUPERVISOR):
        raise ServiceError("invalid", "an approval request is withdrawn by the person or the supervisor", 400)
    n = _version_number(version)
    p = _row(db, plan_id)
    visuals._unlocked(p["root_id"])
    with plan_docs.revision_guard(db, p["id"], withdrawing=True):
        p = _row(db, p["id"])
        v = _latest_of(db.conn, p, n)
        if p["state"] != "open" or v["state"] != V_ASKING or v["approved_at"] is not None:
            raise ServiceError("not_asking", f"version {n} has no pending approval request", 409)
        share = db.conn.execute("SELECT doc_id FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL",
                                (p["id"],)).fetchone()
        if share is not None:
            if v["library_rev"] is None:
                raise ServiceError("library_refused", "The Library has no matching frozen version to reopen.", 409)
            frozen = _in_library("reopen this plan", lambda: live_docs._library_freeze(
                share["doc_id"], reopen=True, expected_frozen=v["library_rev"]))
            if frozen is not None:
                raise ServiceError("library_refused", "The Library still has a frozen version of this plan.", 409)
        with db.tx() as c:
            if share is not None:
                shared_docs.record_freeze(db, share["doc_id"], v["library_rev"], True, time.time(),
                                          plan_id=p["id"], by=by, connection=c)
            # Only for a plan that isn't shared: a Library plan's verdict names its version
            # (came_in_as), and a revision made here would be sent to the Library.
            rev = p["rev"]
            if not db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone():
                rev = _next_rev_of_same_text(c, db, p)  # before the version an unwritten draft reads from goes
            _delete_ask(c, p["id"], v)
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=rev)
    return {"version": n, "rev": rev}


def _next_rev_of_same_text(c, db: DB, p: dict) -> int:
    """Give plan ``p``'s current text a new revision number, on ``c``: what a window drew at the old
    one is out of date, so its verdict is refused (``stale``)."""
    from brindle import plan_docs

    cur = plan_docs.revision(db, p["id"])
    plan_docs.keep(c, cur)
    rev = db.next_plan_rev(c, p["id"])
    at = time.time()
    plan_docs.insert_revision(c, p["id"], rev, cur["author"], plan_docs.DRAFT, cur["lede"], cur["sections"],
                              cur["markdown"], cur["decisions"], cur["split"], cur["ask"], [], at,
                              title=cur.get("title"))
    c.execute("UPDATE plans SET rev=?, updated_at=? WHERE id=?", (rev, at, p["id"]))
    return rev


def _delete_ask(c, plan_id: str, version: dict) -> None:
    c.execute("DELETE FROM plan_versions WHERE plan_id=? AND version=? AND state=? AND approved_at IS NULL",
              (plan_id, version["version"], V_ASKING))
    c.execute("INSERT INTO plan_version_watermarks (plan_id, version) VALUES (?,?)"
              " ON CONFLICT(plan_id) DO UPDATE SET version=MAX(plan_version_watermarks.version, excluded.version)",
              (plan_id, version["version"]))
    c.execute("UPDATE plan_shares SET approve_wanted=NULL WHERE plan_id=? AND json_extract(approve_wanted,'$.rev')=?",
              (plan_id, version["rev"]))


def record_library_freeze(db: DB, plan_id: str, asked_by: str, *, now: float | None = None) -> str | None:
    """A sync's view of the Library's live-draft freeze (shared_docs._sync, which holds the
    plan's revision guard). A freeze that came in here, made in another window, on another
    machine or by a teammate, is someone asking for approval of that text: it becomes the
    next version, ``asking``, at the Library's frozen rev, asked by whoever its ``freeze:<rev>``
    event names (the relay's word on who froze it), else ``asked_by``. Recorded
    once per frozen rev: the check and the insert are one transaction, so a second sync, or
    ask_for_approval landing the same freeze, finds it there. A reopen of a freeze nobody
    has approved here takes its version back, so the text is a draft again. Its number
    stays reserved. Returns ``"asked"``, ``"withdrawn"`` or None."""
    from brindle import plan_docs

    at = time.time() if now is None else now
    with db.tx() as c:
        p = c.execute("SELECT id, root_id, rev, state FROM plans WHERE id=?", (plan_id,)).fetchone()
        share = c.execute("SELECT remote_rev, local_rev, review FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL",
                          (plan_id,)).fetchone()
        review = json.loads(share["review"] or "{}") if share is not None else {}
        draft = review.get("draft")
        if p is None or p["state"] != "open" or not isinstance(draft, dict):
            return None
        frozen, latest = draft.get("frozen"), _latest_version(c, plan_id)
        if frozen is None:
            # Only on positive evidence that this version's own freeze was withdrawn: a version asked
            # before the live draft opened holds the Library's head, which no reopen takes back.
            if (latest is None or latest["state"] != V_ASKING or latest["approved_at"] is not None
                    or latest["library_rev"] is None or latest["rev"] != p["rev"]
                    or not _withdrawn_there(c, plan_id, share, latest["library_rev"])):
                return None
            _delete_ask(c, plan_id, latest)
            outcome = "withdrawn"
        else:
            if (type(frozen) is not int or share["remote_rev"] != frozen or share["local_rev"] != p["rev"]
                    or c.execute("SELECT 1 FROM plan_versions WHERE plan_id=? AND library_rev=?",
                                 (plan_id, frozen)).fetchone() is not None
                    or not _draft_open(dict(p), latest)):
                return None
            plan_docs.keep(c, plan_docs.revision(db, plan_id))      # a version points at a stored revision
            # Who froze it, as its freeze event has it (the relay names them), over the caller's guess,
            # which is who last wrote the text: a person asking on a teammate's words is the person.
            froze = c.execute("SELECT actor FROM plan_history_events WHERE plan_id=? AND event_key=?",
                              (plan_id, f"freeze:{frozen}")).fetchone()
            _insert_ask(c, plan_id, _next_version(c, plan_id, frozen), p["rev"],
                        froze["actor"] if froze else asked_by, at, frozen)
            outcome = "asked"
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=plan_id, rev=p["rev"])
    return outcome


def _withdrawn_there(c, plan_id: str, share, library_rev: int) -> bool:
    """Whether the Library withdrew its version at ``library_rev``. A newer Library lists its
    versions, and only a row it marks withdrawn says so: a new draft started on a version
    (POST /design/draft) leaves it asking, sign-offs and all. An older one lists none, and then
    the reopen recorded for that freeze is the evidence."""
    from brindle.pro import shared_docs

    versions = json.loads(share["review"] or "{}").get("versions")
    if isinstance(versions, list):
        row = shared_docs.library_version(versions, library_rev)
        return row is not None and row.get("state") == shared_docs.WITHDRAWN
    return c.execute("SELECT 1 FROM plan_history_events WHERE plan_id=? AND event_key=?",
                     (plan_id, f"reopen:{library_rev}")).fetchone() is not None


def _check_draft(db: DB, p: dict, rev: Any) -> dict | None:
    """Refuse unless ``rev`` is the newest revision of an open draft on plan ``p``;
    returns the plan's latest version, if any."""
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    if p["state"] == WRITING:
        raise ServiceError("writing", "the supervisor is still writing this plan", 409)
    if rev != p["rev"]:
        raise ServiceError("stale", f"the plan has a newer revision (r{p['rev']}); read that one", 409, rev=p["rev"])
    latest = db.latest_plan_version(p["id"])
    if not _draft_open(p, latest):
        raise ServiceError("no_draft", f"version {latest['version']} is this text already; there is no new draft", 409)
    if p["state"] not in ("open", "redirected"):
        raise ServiceError("decided", "this plan is already decided", 409)
    return latest


def _library_ask(db: DB, p: dict, rev: int, at: float) -> tuple[int, int | None]:
    """A shared plan's side of an ask: ``(rev, library_rev)``. With a live draft the
    Library freezes it, which is what asks the reviewers, and the sync after brings
    the frozen text in (``rev`` is then that revision). Without one, ``library_rev``
    is the Library revision already holding ``rev``, if any. None for an unshared
    plan, or one whose Team plan has ended."""
    from brindle.pro import shared_docs

    row = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (p["id"],)).fetchone()
    if row is None or shared_docs.lapse_stands(row, p):
        return rev, None
    if not isinstance(json.loads(row["review"]).get("draft"), dict):
        return rev, row["remote_rev"] if row["local_rev"] == rev else None
    from brindle.pro import live_docs

    if live_docs.unsent(db, row["doc_id"]):
        raise ServiceError("unsent", "edits made here haven't reached the Library yet, so nothing was frozen. "
                                     "Ask again in a moment.", 409)
    try:
        frozen = live_docs._library_freeze(row["doc_id"], False)
    except Exception as e:  # noqa: BLE001 - refused or unreachable: nothing was asked
        raise ServiceError("library_refused", f"The Library couldn't freeze this draft: {redact.mask(str(e))}",
                           503) from e
    earlier = next((v for v in db.plan_versions(p["id"]) if v["library_rev"] == frozen), None)
    if type(frozen) is not int or earlier is not None:
        # An earlier version's freeze is not this draft's: its sign-offs must not count for a new version.
        held = f" It still has version {earlier['version']} frozen." if earlier else ""
        raise ServiceError("library_refused", f"The Library didn't freeze this draft.{held}", 409)
    shared_docs.record_freeze(db, row["doc_id"], frozen, False, at, plan_id=p["id"])
    try:
        shared_docs.sync(db, p["id"])
    except Exception:  # noqa: BLE001 - the freeze stands: a later sync brings the text in
        log.info("brindle: couldn't sync plan %s after freezing it", p["id"], exc_info=True)
    synced = _row(db, p["id"])
    return (synced["rev"] if came_in_as(db, synced, frozen) else rev), frozen


def approve_version(db: DB, plan_id: str, version: Any, *, approval: Any, now: float | None = None) -> dict:
    """Record an approval of Version ``version`` (the person's, from a trusted approval
    source; reviewers' sign-offs count through the gate). Counts only sign-offs and
    approvals given on that version: nothing given on an earlier version carries.
    Moves the version to ``approved`` once its gate is ready. Refused (``archived``) for a
    version that isn't the latest. An approval already made (another window) stands: it is
    returned, never made twice. Approving releases nothing: :func:`build` does."""
    from brindle import plan_docs

    _person_only(plan_id, approval, "approves a plan's version")
    p = _row(db, plan_id)
    visuals._unlocked(p["root_id"])
    n = _version_number(version)
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        # Validate and claim under the write lock: an ask, approval or build may have landed meanwhile.
        p = _row(db, p["id"])
        v = _latest_of(c, p, n)
        if p["state"] != "open":
            raise ServiceError("decided", "this plan is closed or its changes were requested", 409)
        approved = v["state"] == V_ASKING
        if approved:
            shut = _gate(c, p, v)
            if shut is not None and shut["state"] in GATE_SHUT:
                raise ServiceError("gate_closed", shut["reason"], 409)
            c.execute("UPDATE plan_versions SET state=?, approved_at=? WHERE plan_id=? AND version=? AND state=?",
                      (V_APPROVED, at, p["id"], n, V_ASKING))
            plan_docs.record_event(c, p["id"], f"verdict:{v['rev']}", "sign_off", plan_docs.PERSON, at, rev=v["rev"])
            from brindle import plan_ownership

            plan_ownership.cast_picks(c, p, plan_docs.confirmed(db, p), v["rev"], at)  # F1: the person's votes kept
        elif v["state"] != V_APPROVED:
            raise ServiceError("decided", f"version {n} is already {v['state']}", 409)
    if approved:
        bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=p["rev"])
    return {"version": n, "state": V_APPROVED, "approved": approved}


def _person_only(plan_id: str, approval: Any, what: str) -> None:
    """Refuse unless the person, through a trusted approval source, is the one acting."""
    from brindle import approval_sources

    visuals.require_enabled()
    if not isinstance(approval, approval_sources.Approval):
        approval = None
    if not approval_sources.may_release(approval_sources.Release(plan_id, approval)):
        raise ServiceError("forbidden", f"only the person {what}, from the app", 403)


def _version_number(version: Any) -> int:
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ServiceError("invalid", "version (the plan version on screen) is a number from 1", 400)
    return version


def _latest_of(c, p: dict, n: int) -> dict:
    """Plan ``p``'s version ``n``, read on ``c``, refusing one that doesn't exist (``not_found``)
    or isn't the latest (``not_latest``)."""
    v = _version_row(c, p["id"], n)
    if v is None:
        raise ServiceError("not_found", f"this plan has no version {n}", 404)
    latest = _latest_version(c, p["id"])
    if latest["version"] != n:
        raise ServiceError("not_latest", f"version {n} isn't the latest; version {latest['version']} is", 409,
                           version=latest["version"])
    return v


def _build_version(db: DB, p: dict, n: int, expected_hold: str | None) -> dict:
    visuals._unlocked(p["root_id"])
    v = _latest_of(db.conn, p, n)
    if v["state"] == V_BUILDING:
        return v
    if v["as_built_commit"] is not None:
        raise nothing_to_build(n)
    if v["state"] == V_SHIPPED:
        if v["built_at"] is None:       # its work waits: shipping approved no Build
            raise ServiceError("not_approved", f"version {n} is marked shipped: move it back before building it", 409)
        return v
    if p["state"] != "open":
        raise ServiceError("decided", "this plan is closed or its changes were requested", 409)
    if _draft_open(p, v):
        raise ServiceError("draft_open", f"a new draft is open on version {n}: ask for approval of it, or "
                                         "discard it, first", 409)
    if v["state"] != V_APPROVED:
        raise ServiceError("not_approved", f"version {n} isn't approved yet", 409)
    shut = _gate(db.conn, p, v)
    if shut is not None and shut["state"] in GATE_SHUT:
        raise ServiceError("gate_closed", shut["reason"], 409)
    if expected_hold is not None and not db.conn.execute(
            "SELECT 1 FROM plan_shares WHERE plan_id=? AND approve_wanted=?", (p["id"], expected_hold)).fetchone():
        raise ServiceError("withdrawn", "The held approval has changed.", 409)
    return v


def build(db: DB, plan_id: str, version: Any, *, approval: Any, now: float | None = None,
          reply: ApprovalReply | None = None, expected_hold: str | None = None,
          take: tuple[list[str] | None] | None = None, client=None, store=None) -> dict:
    """The person's Build on Version ``version``: only the latest version, only once it is
    approved, and only with no draft open. Moves it to ``building``, archives every earlier
    version (a paused one included, whose held work goes on under this version), and
    releases the plan's held work. Refused (``not_latest``, ``not_approved``,
    ``draft_open``) otherwise. The checks and the claim are one transaction, so a second
    Build (another window) finds the version building and releases nothing again. HTTP
    handlers supply ``reply`` so the work is released only once the response is written
    (ApprovalReply). A held approval that builds (settle_held_approval) names itself in
    ``expected_hold``: it builds only while still held, and starting the build is what lets
    it go. Once started, the supervisor is told its tasks start. A version made by
    "Approve as built" (brindle.plan_as_built) is never built (``as_built``).
    ``take`` asks the Library for parts in place of a whole-plan claim."""
    from brindle import agents, approval_sources, plan_docs

    _person_only(plan_id, approval, "builds a plan")
    sender_id = PERSON_SENDER if approval_sources.from_person(approval) else None
    n = _version_number(version)
    at = time.time() if now is None else now
    archived: list[int] = []
    paused = None
    from brindle import plan_ownership

    with plan_docs.revision_guard(db, plan_id):
        p = _row(db, plan_id)
        v = _build_version(db, p, n, expected_hold)
        claim = plan_ownership.prepare_build_claim(db, p, v, take=take, client=client, store=store)
        block = None
        if claim is not None:
            # Signing off can change the gate. Check again before asking for a claim.
            v = _build_version(db, _row(db, plan_id), n, expected_hold)
            block = claim(v)
        try:
            with db.tx() as c:
                # The Library call held no database write lock. Validate against any edits made during it.
                p = _row(db, plan_id)
                v = _build_version(db, p, n, expected_hold)
                started = v["state"] not in (V_BUILDING, V_SHIPPED)
                if started:
                    archived, paused, queued = _mark_building(db, c, p, v, at, sender_id=sender_id)
                    if reply is not None:
                        reply.hold(db, p["id"], p["root_id"])
        finally:
            # Keep the Library's answer even if a concurrent local edit stopped the build.
            if block is not None:
                plan_ownership.apply_ownership(db, plan_id, block)
    if started:
        if paused is not None:      # the pause is over: its held work goes on under this version
            bus.publish_agent(db, "plan.resumed", p["root_id"], visual=p["id"], version=n, archived=paused)
        bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=p["rev"])
        bus.publish_agent(db, "message.queued", p["root_id"], message_id=queued, sender_id=sender_id)
        try:
            agents.flush(db, p["root_id"])
        except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
            log.warning("brindle: couldn't tell %s that plan %s is building now; it stays queued", p["root_id"],
                        p["id"], exc_info=True)
        if reply is None:
            _dispatch_approved_tasks(db, p["root_id"])
    return {"version": n, "state": V_BUILDING, "started": started, "archived": sorted(archived)}


def build_feedback(db: DB, c, p: dict, v: dict) -> list[str]:
    """The person's picks and open comments, as lines of the message that starts the build of version
    ``v`` of plan ``p``. The comments are marked sent, in the caller's transaction."""
    from brindle import plan_answers, plan_docs

    picks = plan_docs.confirmed(db, p)
    own = plan_answers.chosen(c, p, picks)
    doc, _, threads = plan_docs.pending(db, p, for_build=True)
    plan_docs.mark_sent(c, threads, v["rev"])
    return [*_pick_lines(p, picks, own, plan_docs.teammate_names(db, p["id"])), *doc]


def build_instructions(plan_id: str) -> str:
    """Shared kickoff for local builds, Library imports and linked sessions."""
    return (
        "Before implementing or assigning more work, confirm the plan is building with "
        f'read_plan_state(plan_id="{plan_id}"). '
        f'Read it with read_plan(plan_id="{plan_id}") and confirm the revision is still building. '
        "Read every section, decision and split card, including dependencies, and apply the person's "
        "choices and feedback. Check list_tasks for existing work. "
        "With Autopilot on, call get_progress and then set_goal now, "
        "even if doing the work yourself. Record the approved outcome and a milestone with a targeted "
        "check for each requirement this session owns. Update outdated milestones for this plan, "
        "preserve matching results and other plans, and cover integration "
        "where parts depend on each other. Verify coverage with get_progress before proceeding. "
        "Skip work already queued, running or complete."
    )


def _mark_building(db: DB, c, p: dict, v: dict, at: float, *, sender_id: str | None):
    n = v["version"]
    c.execute("UPDATE plan_versions SET state=?, built_at=? WHERE plan_id=? AND version=? AND state=?",
              (V_BUILDING, at, p["id"], n, V_APPROVED))
    c.execute("UPDATE plan_shares SET approve_wanted=NULL WHERE plan_id=?", (p["id"],))
    # The draft check pins p to the version being built. Queue its feedback with the build.
    header = (f"The person is building version {n} of plan {p['id']} (r{v['rev']}). "
              f"This plan's cards can start now. {build_instructions(p['id'])}")
    queued = _queue_message(c, p["root_id"], "\n".join([header, *build_feedback(db, c, p, v)]), plan_id=p["id"],
                            sender_id=sender_id)
    paused = c.execute("SELECT MAX(version) FROM plan_versions WHERE plan_id=? AND state=?",
                       (p["id"], V_PAUSED)).fetchone()[0]
    archived = [r[0] for r in c.execute(
        "UPDATE plan_versions SET state=?, archived_at=? WHERE plan_id=? AND version<? AND state<>?"
        " RETURNING version", (V_ARCHIVED, at, p["id"], n, V_ARCHIVED)).fetchall()]
    # plans.state 'approved' is building: holding() lets its queued work go.
    c.execute("UPDATE plans SET state='approved', updated_at=? WHERE id=?", (at, p["id"]))
    _link_queued_milestones(db, c, p["root_id"])
    return archived, paused, queued


def start_draft(db: DB, plan_id: str, *, author: str, rev: Any = None, on_screen_version: Any = NOT_SAID,
                now: float | None = None, preserve_signoffs: bool = False) -> dict:
    """Open a new draft on the plan, from its latest version's text (an edit, a supervisor
    revision or a restore on a frozen version starts one). If that version is building,
    pause it (``paused``): its queued plan work waits, running workers are left running,
    and the person is told three ways (pause_notice). Returns ``{"draft_rev", "paused"}``.
    A draft already open (another window started one) is that draft: it is returned, never
    replaced by a second one. A caller that sends ``rev`` or ``on_screen_version``, what is
    on its screen, is refused (``stale``) once the plan has moved past it.
    An accepted request to revise the plan whose draft wasn't open yet takes this one,
    whoever starts it (plan_revision_requests.opened). ``preserve_signoffs``, which one still waiting
    for its draft also sets: see _library_draft."""
    from brindle import plan_as_built, plan_docs, plan_revision_requests

    if author not in (plan_docs.PERSON, plan_docs.SUPERVISOR):
        raise ServiceError("invalid", "a draft is started by the person or the supervisor", 400)
    visuals.require_enabled()
    p = _row(db, plan_id)
    visuals._unlocked(p["root_id"])
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]):
        p = _row(db, p["id"])
        _check_on_screen(p, rev)
        _check_version_on_screen(db.conn, p, on_screen_version)     # before the sync, which can record a freeze
        if not _draft_open(p, db.latest_plan_version(p["id"])) and p["state"] in ("open", "redirected", "approved"):
            # Before anything here: refused or unreachable, no draft is started.
            # Whoever opens it, an accepted request still waiting for its draft takes this one
            # (plan_revision_requests.opened), so its terms hold here too.
            _library_draft(db, p, at, preserve_signoffs=preserve_signoffs
                           or plan_revision_requests.unopened(db.conn, plan_id=p["id"]))
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        # Read again under the write lock: a draft started meanwhile is the one to keep.
        p = _row(db, p["id"])
        _check_on_screen(p, rev)
        versions = db.plan_versions(p["id"])
        latest = versions[-1] if versions else None
        if _draft_open(p, latest):
            return {"draft_rev": p["rev"], "paused": any(v["state"] == V_PAUSED for v in versions),
                    "started": False}
        if p["state"] not in ("open", "redirected", "approved"):
            raise ServiceError("decided", "this plan is closed; a new draft can't be started on it", 409)
        paused = latest["state"] == V_BUILDING
        plan_docs.keep(c, plan_docs.revision(db, p["id"]))     # the version's own text, which the draft starts from
        rev = db.next_plan_rev(c, p["id"])
        plan_revision_requests.opened(c, p["id"], rev)      # judged on the plan as it still is
        # The draft is the plans row's next revision, holding the version's text; it is stored as
        # a revision of its own (plan_docs.revision reads who opened it here) when it is first changed.
        plan_docs.record_event(c, p["id"], f"{plan_docs.DRAFT}:{rev}", plan_docs.DRAFT, author, at, rev=rev,
                               version=latest["version"])
        # A building plan is open again, so holding() holds its queued work; running workers run on.
        c.execute("UPDATE plans SET rev=?, state=CASE WHEN state='approved' THEN 'open' ELSE state END,"
                  " updated_at=? WHERE id=?", (rev, at, p["id"]))
        # Who the version still owes an ask, as the draft starts: a discard puts it back (discard_draft).
        c.execute("UPDATE plan_shares SET reviewers_at_draft=json_object('wanted', reviewers_wanted) WHERE plan_id=?",
                  (p["id"],))
        plan_as_built.close_for_draft(c, p["id"], latest["version"], at)
        if paused:
            c.execute("UPDATE plan_versions SET state=?, paused_at=? WHERE plan_id=? AND version=?",
                      (V_PAUSED, at, p["id"], latest["version"]))
    if paused:
        notice = pause_notice(db, p["root_id"], p["id"])
        if notice is not None:      # the session chat line
            bus.publish_agent(db, "plan.paused", p["root_id"], visual=p["id"], version=notice["version"],
                              draft_rev=notice["draft_rev"], ways_out=notice["ways_out"], text=paused_text(notice))
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=rev)
    return {"draft_rev": rev, "paused": paused, "started": True}


def _check_on_screen(p: dict, rev: Any) -> None:
    if rev is not None and rev != p["rev"]:
        raise ServiceError("stale", f"the plan has a newer revision (r{p['rev']}); read that one", 409, rev=p["rev"])


def _check_version_on_screen(c, p: dict, on_screen_version: Any) -> None:
    """Refuse (``stale``) a window that shows another version than plan ``p``'s latest: an ask made or
    withdrawn since it was drawn, which a shared plan's revision number doesn't show."""
    if on_screen_version is NOT_SAID:
        return
    latest = _latest_version(c, p["id"])
    if on_screen_version != (latest["version"] if latest else None):
        raise ServiceError("stale", "the plan's version has changed; read it again", 409, rev=p["rev"])


def _library_draft(db: DB, p: dict, at: float, *, preserve_signoffs: bool = False) -> None:
    """A shared plan's side of a new draft: the Library's live draft, frozen while its latest
    version is out for sign-off, opens for editing again (shared_docs.open_draft: a newer Library
    keeps the version and its sign-offs; an older one reopens it, as before). A failed call is
    unknown, so nothing is started. ``preserve_signoffs`` (an accepted request to revise, which the
    daemon may finish later): an older Library is refused (``draft_unsupported``), and only the
    account that shared the plan, by the one sign-in read here, opens it."""
    from brindle.pro import analysis_docs, shared_docs

    def opening() -> None:
        client = store = None
        share = shared_docs.link(db, p["id"]) if preserve_signoffs else None
        if share is not None and share["doc_id"] is not None and not shared_docs.lapse_stands(share, p):
            client, store = analysis_docs._session()
            try:
                ent = shared_docs._require_team(store)
            except analysis_docs.NotEntitled:
                # As a sync does: once the server confirms that Team has ended, this is a personal doc.
                if shared_docs._note_ended(db, p, shared_docs._issued(client, store)):
                    return
                raise
            try:
                shared_docs._own(share, ent)
            except RuntimeError as e:
                raise ServiceError("not_sharer", str(e), 409) from e
        shared_docs.open_draft(db, p["id"], client=client, store=store, now=at, preserve_signoffs=preserve_signoffs)

    _in_library("open a new draft of this plan", opening)


def _in_library(couldnt: str, call: Callable[[], Any]) -> Any:
    """Make a shared plan's Library call, which a ServiceError leaves as it is and any other
    failure (refused or unreachable) turns into ``library_refused`` saying the Library
    couldn't ``couldnt``: the call is unknown, so the caller changes nothing here."""
    try:
        return call()
    except ServiceError:
        raise
    except Exception as e:  # noqa: BLE001 - refused or unreachable
        raise ServiceError("library_refused", f"The Library couldn't {couldnt}: {redact.mask(str(e))}", 503) from e


# The ways out of "Building paused": build the next version, or discard the draft.
BUILD_NEXT, DISCARD_DRAFT = "build_next", "discard_draft"


def pause_notice(db: DB, root_id: str, plan_id: str | None = None) -> dict | None:
    """The "Building paused" notice of session ``root_id``'s plan ``plan_id`` (or its oldest
    paused one), or None: ``{plan_id, version,
    draft_rev, ways_out: ["build_next", "discard_draft"]}``, the one source the Inbox card,
    the reader banner and the session chat line are drawn from. Once the next version is
    asked, discarding no longer resumes the paused one, so building the next is the way out."""
    paused = ((p, versions, v) for p in open_plans(db, root_id) if plan_id in (None, p["id"])
              for versions in (db.plan_versions(p["id"]),) for v in versions if v["state"] == V_PAUSED)
    p, versions, held = next(paused, (None, None, None))
    if held is None:
        return None
    latest = versions[-1]
    ways = [BUILD_NEXT, DISCARD_DRAFT] if held["version"] == latest["version"] and _draft_open(p, latest) \
        else [BUILD_NEXT]
    # Once the next version is asked there is no draft: the plan's revision is that version's.
    return {"plan_id": p["id"], "version": held["version"], "draft_rev": p["rev"] if _draft_open(p, latest) else None,
            "ways_out": ways}


def paused_text(notice: dict) -> str:
    """The pause notice in the person's words, naming its ways out."""
    n = notice["version"]
    ways = ["build the next version (ask for approval, approve, build)"]
    if DISCARD_DRAFT in notice["ways_out"]:
        ways.append(f"discard the new draft to resume version {n}")
    return f"Building version {n} is paused while a new draft is open; its queued work waits. To go on, " \
           f"{' or '.join(ways)}."


def paused_inbox_items(db: DB, repo_root: str | None) -> list:
    """The Inbox's "Building paused" cards (InboxItemDTO, kind ``plan_paused``), one per
    paused plan in ``repo_root`` (every repo when None)."""
    from brindle.service.dto import InboxItemDTO

    if not visuals.enabled():       # nothing is held while plans are off
        return []
    out = []
    for r in db.conn.execute("SELECT DISTINCT p.id, p.root_id FROM plans p JOIN plan_versions v ON v.plan_id=p.id"
                             " WHERE v.state=? ORDER BY p.created_at", (V_PAUSED,)).fetchall():
        notice = pause_notice(db, r["root_id"], r["id"])
        root = db.get_agent(r["root_id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if notice is None or ws is None or (repo_root and ws.repo_root != repo_root):
            continue
        title = db.conn.execute("SELECT title FROM visuals WHERE id=?", (notice["plan_id"],)).fetchone()
        out.append(InboxItemDTO(kind="plan_paused", reason=paused_text(notice), detail=title[0] if title else None,
                                request_id=f"{notice['version']}:{notice['draft_rev']}", visual_id=notice["plan_id"],
                                visual_kind="plan", agent_id=root.id, workspace_id=root.workspace_id,
                                root_id=root.id))
    return out


APPROVED_KIND = "plan_approved"     # the Inbox kind of a teammate's approval of the author's version


def approval_inbox_items(db: DB, repo_root: str | None, me: str | None) -> list:
    """The Inbox's "Maya approved Version 2" notices (InboxItemDTO, kind ``plan_approved``) for
    account ``me``, the author of the plans they are about: one per teammate and version they
    signed off, read from the plan's kept history (plan_history_events, which the Library sync
    and the live channel write: shared_docs._record_signatures). A notice stays until the
    person dismisses it: through Build, a later version and a sign-off the Library withdrew.
    The notice and its dismissal key use the same local approval number as the author's reader."""
    from brindle import plan_docs
    from brindle.service.dto import InboxItemDTO, PersonDTO

    if me is None or not visuals.enabled():
        return []
    out: list = []
    plan: dict = {}
    for r in db.conn.execute(
            "SELECT e.plan_id, e.actor, v.version, p.root_id, s.doc_id, MIN(e.at) AS at FROM plan_history_events e"
            " JOIN plan_shares s ON s.plan_id=e.plan_id JOIN plans p ON p.id=e.plan_id"
            " JOIN plan_versions v ON v.plan_id=e.plan_id AND v.library_rev=e.version"
            " WHERE s.owner=? AND e.kind='sign_off' AND e.actor LIKE ?"
            " GROUP BY e.plan_id, v.version, e.actor ORDER BY at, e.plan_id, e.actor",
            (me, plan_docs.TEAMMATE + "%")).fetchall():
        sub = r["actor"][len(plan_docs.TEAMMATE):]
        root = db.get_agent(r["root_id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if sub == me or ws is None or (repo_root and ws.repo_root != repo_root):
            continue
        if r["plan_id"] not in plan:
            title = db.conn.execute("SELECT title FROM visuals WHERE id=?", (r["plan_id"],)).fetchone()
            plan[r["plan_id"]] = (plan_docs.teammate_names(db, r["plan_id"]), title[0] if title else None)
        names, title = plan[r["plan_id"]]
        out.append(InboxItemDTO(
            kind=APPROVED_KIND, reason=f"{names.get(sub) or 'A teammate'} approved Version {r['version']}",
            detail=title, from_person=PersonDTO(sub=sub, name=names.get(sub)),
            plan_version=r["version"], request_id=f"{r['version']}:{sub}", visual_id=r["plan_id"],
            doc=r["doc_id"], visual_kind="plan", agent_id=root.id, workspace_id=root.workspace_id,
            root_id=root.id))
    return out


# -- compared with the code (brindle.plan_as_built) --------------------------------------

COMPARE_KIND = "plan_compare"       # the Inbox kind of a comparison that waits on the person
COMPARED_KIND = "plan_compared"     # the Inbox kind of its notices: the code matches, or the plan was updated


def require_repo_supervisor(db: DB, caller: Agent | None, p: dict) -> str:
    """The session of ``caller``, refused unless ``caller`` is its supervisor and it is in the
    repository of plan ``p`` (as ``get`` gives it): who may ask for a comparison for the person."""
    root, ws = visuals._session(db, caller)
    if caller.id != root.id or not paths.same(ws.repo_root, p["visual"]["repo_root"]):
        raise ServiceError("forbidden", "Only a supervisor in the plan's repository can start this.", 403)
    return root.id


def comparison_standing(db: DB, p) -> dict | None:
    """Where plan ``p``'s latest comparison with the code stands, or None when it has none for
    its latest version: ``{version, state, turn, turn_of, undecided, next, latest}``.
    ``turn_of`` is ``person``, ``session`` or None when nothing waits on anyone.
    ``version`` is the one compared; ``latest`` is the plan's latest version row. The one
    reading of a comparison that chat, ``brindle plans`` and the Inbox share."""
    from brindle import plan_as_built as built

    latest = db.latest_plan_version(p["id"])
    row = db.conn.execute("SELECT * FROM plan_comparisons WHERE plan_id=? ORDER BY version DESC LIMIT 1",
                          (p["id"],)).fetchone()
    if latest is None or row is None:
        return None
    state = row["state"]
    # "Approve as built" leaves the row on version N, with version N+1 the latest.
    if latest["version"] != row["version"] + (state == built.DONE):
        return None
    states = [r[0] for r in db.conn.execute("SELECT state FROM plan_differences WHERE plan_id=? AND version=?",
                                            (p["id"], row["version"]))]
    undecided = states.count(built.OPEN)
    turn_of = None
    if state == built.COMPARING:
        turn_of = "session"
        doing = "is fixing the code" if built.TO_FIX in states else "is comparing the plan with the code"
        nxt = f"The plan's session {doing}."
    elif state == built.UPDATING:
        turn_of, nxt = "session", "The plan's session is writing the updated plan."
    elif state == built.REVIEW and undecided:
        turn_of, nxt = "person", "Open the plan in the app and choose fix or accept for each difference."
    elif state == built.REVIEW and built.ACCEPTED in states:
        turn_of, nxt = "person", "Update the plan to as-built in the app."
    elif state == built.REVIEW:
        nxt = "The code matches the plan."
    elif state == built.PROPOSED and built._held_text(db.conn, dict(row)) is not None:
        turn_of, nxt = "person", "Read the updated plan in the app and approve it."
    elif state == built.DONE:
        nxt = f"Version {latest['version']} is the plan as built."
    else:
        nxt = "A new draft ended this comparison. Compare again."
    return {"version": row["version"], "state": state, "turn": row["turn"], "turn_of": turn_of,
            "undecided": undecided, "next": nxt, "latest": latest}


def comparison_inbox_items(db: DB, repo_root: str | None, me: str | None) -> list:
    """The Inbox's comparison rows (InboxItemDTO) for the plans of account ``me``, one a plan at
    most: ``plan_compare`` while differences, the update or an updated plan wait on the person, and a
    ``plan_compared`` notice when the code matches or the plan was updated to as-built by itself
    (its history has ``as_built:<rev>``; one the person approved tells nobody). A shared plan
    somebody else owns, or one handed to them, has none. ``request_id`` (``<version>:<turn>``) is what a dismissal is
    kept under, so a later turn shows again."""
    from brindle.plan_ownership import TAKEN
    from brindle.service.dto import InboxItemDTO

    if not visuals.enabled():
        return []
    out = []
    for r in db.conn.execute(
            "SELECT DISTINCT p.id, p.root_id, p.created_at, v.title, s.owner FROM plan_comparisons c"
            " JOIN plans p ON p.id=c.plan_id JOIN visuals v ON v.id=p.id LEFT JOIN plan_shares s ON s.plan_id=p.id"
            " WHERE p.state!=? AND p.id NOT IN (SELECT plan_id FROM plan_archives) ORDER BY p.created_at, p.id",
            (TAKEN,)).fetchall():
        root = db.get_agent(r["root_id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is None or (repo_root and ws.repo_root != repo_root) or r["owner"] not in (None, me):
            continue
        at = comparison_standing(db, r)
        if at is None:
            continue
        kind, version, n = COMPARE_KIND, at["version"], at["undecided"]
        if at["turn_of"] == "person" and at["state"] == "review" and n:
            reason = f"{n} difference{'s' * (n != 1)} from the code to decide"
        elif at["turn_of"] == "person" and at["state"] == "review":
            reason = "Ready to update the plan"      # the fixes are in, and the rest was accepted
        elif at["turn_of"] == "person" and at["state"] == "proposed":
            reason = "An updated plan is ready to read"
        elif at["state"] == "review" and at["turn_of"] is None:
            kind, reason = COMPARED_KIND, "The code matches the plan"
        elif at["state"] == "done" and db.conn.execute(
                "SELECT 1 FROM plan_history_events WHERE plan_id=? AND event_key=?",
                (r["id"], f"as_built:{at['latest']['rev']}")).fetchone():
            kind, version, reason = COMPARED_KIND, at["latest"]["version"], "The plan was updated to as-built"
        else:
            continue
        out.append(InboxItemDTO(
            kind=kind, reason=reason, detail=r["title"], plan_version=version, request_id=f"{version}:{at['turn']}",
            visual_id=r["id"], visual_kind="plan", agent_id=root.id, workspace_id=root.workspace_id, root_id=root.id))
    return out


def discard_draft(db: DB, plan_id: str, *, approval: Any, now: float | None = None) -> dict:
    """The person discards the open draft: its revisions are kept as discarded history
    (plan_docs.discard_draft_revisions), the plan's current revision goes back to the
    latest version's, and a paused version resumes building with no new approval.
    Refused (``no_draft``) when no draft is open: after a discard already made (another
    window), or once the next version was asked."""
    from brindle import plan_docs

    _person_only(plan_id, approval, "discards a plan's draft")
    p = _row(db, plan_id)
    visuals._unlocked(p["root_id"])
    at = time.time() if now is None else now
    _discardable(p, db.latest_plan_version(p["id"]))      # refused here before the Library is asked
    kept_there = _library_discard(db, p)    # before anything here: refused or unreachable, nothing is discarded
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        # Read again under the write lock: a discard, revision or ask may have landed meanwhile.
        p = _row(db, p["id"])
        latest = db.latest_plan_version(p["id"])
        _discardable(p, latest)
        plan_docs.keep(c, plan_docs.revision(db, p["id"]))     # the draft's newest text stays as history
        kept = plan_docs.revision(db, p["id"], latest["rev"])
        discarded = plan_docs.discard_draft_revisions(c, p["id"], latest["rev"], at)
        plan_docs.record_discard(c, p["id"], db.next_plan_rev(c, p["id"]), latest["rev"], at)
        resumed = latest["state"] == V_PAUSED
        # A plan can be marked shipped before it was ever built: its work still waits for Build.
        built = (latest["state"] in (V_PAUSED, V_BUILDING)
                 or latest["state"] == V_SHIPPED and latest["built_at"] is not None)
        # As the code has it and never built: there is no Build for the draft's queued work to wait for.
        unbuildable = not built and latest["as_built_commit"] is not None
        queued = hold_unbuildable(c, p, at) if unbuildable else None
        if resumed:
            c.execute("UPDATE plan_versions SET state=?, paused_at=NULL WHERE plan_id=? AND version=?",
                      (V_BUILDING, p["id"], latest["version"]))
        # Reviewers named on the draft go with it: the version owes an ask only to whom it did before.
        at_draft = c.execute("SELECT reviewers_at_draft FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        if at_draft is not None and at_draft["reviewers_at_draft"] is not None:
            c.execute("UPDATE plan_shares SET reviewers_wanted=?, reviewers_at_draft=NULL WHERE plan_id=?",
                      (json.loads(at_draft["reviewers_at_draft"])["wanted"], p["id"]))
        # A "changes requested" verdict was on the draft discarded with it; an approval stays with its version.
        # `at` is from before the Library was asked: a change since then must not read as later than this.
        c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, state=?,"
                  " updated_at=MAX(updated_at, ?),"
                  " decision=CASE WHEN json_extract(decision, '$.approved') THEN decision END WHERE id=?",
                  (latest["rev"], kept["markdown"], json.dumps(kept["decisions"]), json.dumps(kept["split"]),
                   kept["ask"], "approved" if built or unbuildable else "open", at, p["id"]))
        if built:       # after the plans row is back on the version's rev, which linking reads
            _link_queued_milestones(db, c, p["root_id"])
        title = kept.get("title") or _title(kept["markdown"])
        if title:
            c.execute("UPDATE visuals SET title=? WHERE id=?", (title, p["id"]))
    if resumed:
        bus.publish_agent(db, "plan.resumed", p["root_id"], visual=p["id"], version=latest["version"])
    if queued is not None:
        push_queued(db, p["root_id"], queued)
    if built:
        _dispatch_approved_tasks(db, p["root_id"])      # the work the pause or the draft held goes on
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=latest["rev"])
    return {"version": latest["version"], "rev": latest["rev"], "resumed": resumed, "discarded": discarded,
            "library_draft_kept": kept_there}


def _discardable(p: dict, latest: dict | None) -> None:
    """Refuse a discard of plan ``p`` that can't be made: no version to go back to, no draft
    open on the latest version, or the plan is closed."""
    if latest is None or latest["state"] == V_ARCHIVED:
        raise ServiceError("no_version", "this plan has no version to go back to yet", 409)
    if not _draft_open(p, latest):
        raise ServiceError("no_draft", f"version {latest['version']} has no new draft to discard", 409)
    if p["state"] not in ("open", "redirected"):
        raise ServiceError("decided", "this plan is closed", 409)


def _library_discard(db: DB, p: dict) -> bool:
    """A shared plan's side of a discard: the Library's live draft goes back to its latest
    version, sign-offs intact (shared_docs.discard_library_draft). True when the Library has no
    way to take its draft back (an older server): it stays open there, and the person is told
    that the discard was made here only. A failed call is unknown, so nothing is discarded."""
    from brindle.pro import shared_docs

    return _in_library("discard this plan's draft, so nothing was discarded",
                       lambda: shared_docs.discard_library_draft(db, p["id"]) == shared_docs.KEPT_THERE)
