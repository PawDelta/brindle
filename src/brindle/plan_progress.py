"""Progress of a plan this machine builds, published to the Library
(docs/design/plan-ownership/spec.md, w8).

The progress item is each split worker's state as the plan's reader shows it
(``plans._board``: queued, working, in review, merged, cancelled), tied to the
build claim it belongs to (the server's ``build.at``, echoed unchanged) and the
building supervisor's agent id. It is sent with ``PUT …/ownership/progress``.

An event is a change of that board: a task that starts, goes to review, merges
(the last merge ships the plan) or is cancelled. The daemon's background pass
(``shared_docs.sync_open``, every 30 seconds, off every merge's way) looks for
one in each plan this account builds and publishes it (``sweep``). Publishing
never raises: its outcome is recorded in ``plan_progress``. A publish that
failed (offline, signed out, a server error) is sent again at the next pass; one
whose body the Library refused (422) is sent again once the board changes; a 403 ``forbidden``
means this claim is no longer the current build (or not this account's), and
nothing more is published for it.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from brindle import plan_ownership as po
from brindle.db import DB

log = logging.getLogger(__name__)

FAILED, REFUSED = "failed", "refused"     # plan_progress.owed
# plans.state of a plan whose build runs: approved, or open again (or redirected) while a draft
# revises it: its running workers run on, and their progress is still the claim's.
BUILT_STATES = ("approved", "open", "redirected")
BUILDING = ("building", "paused", "shipped")  # versions whose build claim can still owe progress


def claim_of(review: Any) -> int | None:
    """The build claim (``build.at``) stored with a plan's share, or None without one.
    Only a whole number is a claim: the server refuses any other (422)."""
    build = review.get("build") if isinstance(review, dict) else None
    at = build.get("at") if isinstance(build, dict) else None
    return at if type(at) is int else None


def _in_force(db: DB, plan_id: str) -> dict | None:
    """The newest version building here (or paused), one updated to as-built included. One marked shipped
    before it was built comes after any that was: that one's build still runs."""
    versions = [v for v in db.plan_versions(plan_id) if v["state"] in BUILDING]
    return max(versions, key=lambda v: (v["built_at"] is not None or v["as_built_commit"] is not None,
                                        v["version"]), default=None)


def building(db: DB, plan_id: str) -> dict | None:
    """The version this copy of the plan builds, which its claim is for, or None when it builds none.
    One updated to as-built (plan_as_built) is never built: it is the one built before it."""
    version = _in_force(db, plan_id)
    if version is None or version["as_built_commit"] is None:
        return version
    built = [v for v in db.plan_versions(plan_id) if v["version"] < version["version"]
             and v["built_at"] is not None and v["as_built_commit"] is None]
    return built[-1] if built else None


def claim_here(db: DB, plan_id: str, review: Any, giving_up: bool = False) -> int | None:
    """``claim_of``, unless this copy builds nothing (the build is another copy's) or the claim is
    known to be for another version than the one it builds: an account's claim moves to the plan's
    next version (another copy built it, or this one's Build hasn't reached the Library yet), and
    this copy's work is no progress of that.
    ``giving_up`` a build, a claim of an earlier version counts too: it is the one being released,
    and its last report has to say the workers stopped."""
    claim = claim_of(review)
    version = building(db, plan_id)
    if claim is None or version is None:
        return None
    claimed, ours = review["build"].get("rev"), version["library_rev"]
    if type(claimed) is not int or type(ours) is not int or claimed == ours:
        return claim
    return claim if giving_up and claimed < ours else None


def builder_of(review: Any) -> str | None:
    """The account id that holds the stored build claim, or None."""
    build = review.get("build") if isinstance(review, dict) else None
    by = build.get("by") if isinstance(build, dict) else None
    sub = by.get("id") if isinstance(by, dict) else None
    return sub if isinstance(sub, str) and sub else None


def _share(db: DB, plan_id: str) -> tuple[str, dict] | None:
    row = db.conn.execute("SELECT doc_id, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None or not row["doc_id"]:
        return None
    try:
        review = json.loads(row["review"] or "{}")
    except ValueError:
        return None
    return row["doc_id"], review if isinstance(review, dict) else {}


def _built_plan(db: DB, p: dict) -> dict:
    """The split of the version being built: a draft opened on a building plan may change the
    plans row's split, while the Library takes only the built revision's worker ids. One updated to
    as-built has the built one's split, and its own rev here: cards finished since count too."""
    version = _in_force(db, p["id"])
    if version:
        row = db.conn.execute("SELECT split FROM plan_revisions WHERE plan_id=? AND rev=?",
                              (p["id"], version["rev"])).fetchone()
        if row is not None:
            split = json.loads(row["split"])
            if isinstance(split, list):
                cards = [w for w in split if isinstance(w, dict) and isinstance(w.get("id"), str)]
                return {**p, "rev": version["rev"], "split": cards}
    return p


def _built_split(db: DB, p: dict) -> list[dict]:
    return _built_plan(db, p)["split"]


def body(db: DB, plan_id: str, claim: int) -> dict:
    """The progress item for plan ``plan_id`` under build claim ``claim``: ``{claim, workers, session}``."""
    from brindle import plans

    p = plans._row(db, plan_id)
    workers = [{"id": w["id"], "state": w["state"]} for w in plans._board(db, _built_plan(db, p))]
    return {"claim": claim, "workers": workers, "session": p["root_id"] or None}


def _record(db: DB, plan_id: str, claim: int, tried: dict, *, sent: bool, owed: str | None = None,
            error: str | None = None, stopped: bool = False) -> None:
    """Keep the outcome of one attempt for ``claim``. A row about an older claim starts afresh;
    one about a newer claim (a later sync stored it meanwhile) is left as it is. An earlier body
    that showed a worker running and whose answer never came (``owed`` failed) may be the one the
    Library holds: when this attempt doesn't land either and replaces it as the last tried, it is
    kept as ``sent``, so ``publish_stopped`` still hands its running workers on."""
    text = json.dumps(tried, sort_keys=True)
    with db.tx() as c:
        kept = text if sent else None
        prior = c.execute("SELECT claim, sent, tried, owed FROM plan_progress WHERE plan_id=?", (plan_id,)).fetchone()
        if (kept is None and prior is not None and prior["claim"] == claim and prior["owed"] == FAILED
                and prior["tried"] != text and _shows_running(prior["tried"])):
            kept = prior["tried"]
        c.execute(
            "INSERT INTO plan_progress (plan_id, claim, sent, tried, owed, error, stopped, at)"
            " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(plan_id) DO UPDATE SET"
            " sent=CASE WHEN excluded.sent IS NOT NULL THEN excluded.sent"
            "  WHEN plan_progress.claim=excluded.claim THEN plan_progress.sent END,"
            " stopped=CASE WHEN plan_progress.claim=excluded.claim"
            "  THEN MAX(plan_progress.stopped, excluded.stopped) ELSE excluded.stopped END,"
            " claim=excluded.claim, tried=excluded.tried, owed=excluded.owed, error=excluded.error, at=excluded.at"
            " WHERE excluded.claim >= plan_progress.claim",
            (plan_id, claim, kept, text, owed, error, int(stopped), time.time()))


def _shows_running(text: str | None) -> bool:
    try:
        workers = json.loads(text or "{}").get("workers") or ()
    except (ValueError, AttributeError):
        return False
    return any(isinstance(w, dict) and w.get("state") in po.RUNNING for w in workers)


def _row(db: DB, plan_id: str, claim: int):
    row = db.conn.execute("SELECT * FROM plan_progress WHERE plan_id=?", (plan_id,)).fetchone()
    return row if row is not None and row["claim"] == claim else None


def _send(db: DB, plan_id: str, doc_id: str, item: dict, *, client=None, store=None) -> bool:
    """PUT the progress item and record what became of it. Never raises."""
    from brindle import plan_parts

    status, resp = _put(db, plan_id, doc_id, item, client=client, store=store)
    if not _forbidden(status, resp):
        return status == 200
    took = plan_parts.after_refusal(db, plan_id, item, client=client, store=store)
    if took is None:
        # Not the current claim (released, assigned on, built by someone else) or not this
        # account's build: nothing more is sent for this claim.
        _record(db, plan_id, item["claim"], item, sent=False, error=f"403 {po.FORBIDDEN}", stopped=True)
    return bool(took)


def _forbidden(status: int, resp: dict) -> bool:
    return status == 403 and resp.get("error") == po.FORBIDDEN


def _put(db: DB, plan_id: str, doc_id: str, item: dict, *, action: str = po.PROGRESS, client=None,
         store=None) -> tuple[int, dict]:
    """PUT the item by ``action``'s route: the answer's status (0 without one) and body, its outcome
    recorded, except a 403 ``forbidden``, whose meaning the caller finds out. Never raises."""
    from brindle.pro import analysis_docs as ad

    req = po.request(action, doc_id, item)
    try:
        status, resp = ad._call(req["method"], req["path"], req["body"], client=client, store=store)
    except Exception as e:  # noqa: BLE001 - offline, signed out, not entitled: sent again at the next pass
        log.info("brindle: couldn't publish plan %s's progress", plan_id, exc_info=True)
        _record(db, plan_id, item["claim"], item, sent=False, owed=FAILED, error=type(e).__name__)
        return 0, {}
    if status == 200:
        _record(db, plan_id, item["claim"], item, sent=True)
        return status, resp
    code = resp.get("error") if isinstance(resp.get("error"), str) else None
    error = f"{status} {code}" if code else f"HTTP {status}"
    if status == 422:     # the body itself (a worker id not in the built split): the same body fails again
        _record(db, plan_id, item["claim"], item, sent=False, owed=REFUSED, error=error)
    elif not _forbidden(status, resp):   # the sign-in, a race lost, a write gate, a server error: worth
        _record(db, plan_id, item["claim"], item, sent=False, owed=FAILED, error=error)     # sending as it is
    log.info("brindle: the Library didn't take plan %s's progress (%s)", plan_id, error)
    return status, resp


def publish_progress(db: DB, plan_id: str, *, giving_up: bool = False, client=None, store=None) -> bool:
    """PUT progress with ``plans._board``'s states, the claim they belong to (``build.at``,
    unchanged) and the supervisor's agent id as ``session``. True once the Library took it;
    False without a build claim, for a claim the Library refused for good, or when this
    attempt didn't land (recorded, and sent again at the next event). Never raises. Of a build
    split between people, this account's parts (``plan_parts.publish``); True with none to report."""
    from brindle import plan_parts

    try:
        share = _share(db, plan_id)
        claim = claim_here(db, plan_id, share[1], giving_up) if share else None
        if share is None or claim is None:
            return False
        if plan_parts.is_split(db, plan_id):
            return plan_parts.publish(db, plan_id, giving_up=giving_up, client=client, store=store) is not False
        row = _row(db, plan_id, claim)
        if row is not None and row["stopped"]:
            return False
        return _send(db, plan_id, share[0], body(db, plan_id, claim), client=client, store=store)
    except Exception:  # noqa: BLE001 - publishing never fails the work it reports on
        log.warning("brindle: couldn't publish plan %s's progress", plan_id, exc_info=True)
        return False


def publish_stopped(db: DB, plan_id: str, *, client=None, store=None) -> bool:
    """After the Library refused the board's body (422: a worker id not in the split of the built
    revision), while the last body it took shows a worker working or in review: the smallest body the
    contract guarantees it takes, so it no longer holds that running report (it refuses a release or
    assign, 409 ``task_running``, while it does). Only the worker ids of that last body, which it took
    under this claim and so are all in the built revision's split, each with its state on the board
    now (a worker the board no longer names: as it was, or ``queued`` where it was running). True once
    the Library took it; False when nothing was due or it didn't land (recorded). Never raises."""
    from brindle import plan_parts

    try:
        if plan_parts.is_split(db, plan_id):
            return False        # its report names only parts of the split the Library answered with
        share = _share(db, plan_id)
        claim = claim_here(db, plan_id, share[1], giving_up=True) if share else None    # only a release sends it
        row = _row(db, plan_id, claim) if share is not None and claim is not None else None
        if row is None or row["stopped"] or not row["sent"]:
            return False
        last = [w for w in json.loads(row["sent"]).get("workers") or ()
                if isinstance(w, dict) and isinstance(w.get("id"), str)]
        if not any(w.get("state") in po.RUNNING for w in last):
            return False
        item = body(db, plan_id, claim)
        now = {w["id"]: w["state"] for w in item["workers"]}
        item["workers"] = [{"id": w["id"], "state": now.get(w["id"]) or (
            "queued" if w.get("state") in po.RUNNING else w.get("state"))} for w in last]
        return _send(db, plan_id, share[0], item, client=client, store=store)
    except Exception:  # noqa: BLE001 - publishing never fails the work it reports on
        log.warning("brindle: couldn't publish plan %s's progress", plan_id, exc_info=True)
        return False


def publish_due(db: DB, plan_id: str, *, client=None, store=None) -> bool | None:
    """Publish plan ``plan_id``'s progress if there is something to send: its board changed
    since the Library last took it (an event), or a publish that failed is owed. None when
    nothing was due; else as :func:`publish_progress`. Never raises."""
    from brindle import plan_parts

    try:
        share = _share(db, plan_id)
        claim = claim_here(db, plan_id, share[1]) if share else None
        if share is None or claim is None:
            return None
        if plan_parts.is_split(db, plan_id):
            return plan_parts.publish(db, plan_id, due=True, client=client, store=store)
        row = _row(db, plan_id, claim)
        item = body(db, plan_id, claim)
        text = json.dumps(item, sort_keys=True)
        if row is not None and (row["stopped"] or row["sent"] == text
                                or (row["owed"] == REFUSED and row["tried"] == text)):
            return None
        return _send(db, plan_id, share[0], item, client=client, store=store)
    except Exception:  # noqa: BLE001 - publishing never fails the work it reports on
        log.warning("brindle: couldn't publish plan %s's progress", plan_id, exc_info=True)
        return False


def built_here(db: DB, sub: str, org_id: str | None = None) -> list[str]:
    """The plans shared from this machine whose build claim account ``sub`` holds, or parts of whose
    build: approved, or revised by a draft while their build runs on. ``org_id``: only shares from
    that org (a share older than plan_shares.org_id is kept)."""
    from brindle import plan_parts

    rows = db.conn.execute("SELECT s.plan_id, s.owner, s.review FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                           " JOIN agents a ON a.id=p.root_id"
                           f" WHERE s.doc_id IS NOT NULL AND p.state IN ({','.join('?' * len(BUILT_STATES))})"
                           " AND (? IS NULL OR s.org_id IS NULL OR s.org_id=?)",
                           (*BUILT_STATES, org_id, org_id)).fetchall()
    out = []
    for r in rows:
        try:
            review = json.loads(r["review"] or "{}")
        except ValueError:
            continue
        holds = builder_of(review) == sub or (r["owner"] == sub and plan_parts.held_ids(review, sub))
        if holds and claim_here(db, r["plan_id"], review) is not None:
            out.append(r["plan_id"])
    return out


def sweep(db: DB, sub: str, org_id: str | None = None, *, client=None, store=None) -> int:
    """The background pass: publish what is due for every plan account ``sub`` builds here
    (shared from ``org_id``). Returns how many the Library took."""
    return sum(publish_due(db, pid, client=client, store=store) is True for pid in built_here(db, sub, org_id))
