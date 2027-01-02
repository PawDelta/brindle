"""Shared design docs (brindle Pro, Team plan and up): a plan doc
(:mod:`brindle.plan_docs`) in the Library, where teammates on other machines
read it, comment, suggest, vote and sign off. The contract is
docs/shared-designs-api.md in pawdelta-web.

:func:`share` saves the plan to the person's Library (the default ``Designs``
folder, unless a folder is named) and shares it with a team or the org.
:func:`set_reviewers` edits the required and optional reviewers afterwards.
:func:`sync` brings comments, suggestions, votes and the review state back,
then sends the plan's newest revision and what the person did on the doc.

The Library numbers its own revisions, so ``plan_shares`` keeps which local
revision its head holds. Everything pulled is stored under ``teammate:<sub>``,
whoever wrote it: a pulled row is never the local person's, so a vote from the
Library can't become their confirmed pick. A teammate's open comments and
suggestions are how they ask for changes (the API has no verdict of its own):
Request changes carries them to the supervisor (:func:`plan_docs.pending`).

When a teammate with edit rights changes the text, an open plan that hasn't
changed here takes the Library's head as a new revision. If the plan changed
here too nothing is merged or sent: the build gate's state is ``conflict``
(:func:`plans._gate`) until the Library's head is a revision this plan has.

Once the Library's document has a live draft that can't happen to the
person's writing. This machine keeps a replica of the draft
(:mod:`brindle.plan_drafts`), made from the Library's snapshot and brought up
to it by every sync while the draft is open (:func:`_draft`), and the
person's direct edits and accepted suggestions go into it, not into
revisions (:func:`plan_docs.edit`, :func:`plan_docs.accept`). A sync trades
Loro updates with the relay (a :class:`DraftLink` in ``relays``): first what teammates
typed, then whatever the relay's version lacks from here, worked out afresh
each time, so nothing unsent is lost while there is no link. The text is
never sent as a revision then: the Library refuses one once a draft exists,
and only a freeze there makes a version, which comes in by :func:`_import`
like a teammate's. Revisions made here that the Library never took when its
draft arrives become suggestions on its head (:func:`_carry_over`).
Comments and suggestions stay threads, placed in the draft's text with the
Loro cursor they were made with, which goes up with them; the draft's
updates go first, so what they name is there. A suggestion accepted in the
draft goes up as ``DRAFT_ACCEPT``, which marks it and applies no text.

What the person writes after sharing goes up as theirs: comments, replies,
suggestions, thread actions and votes. What they wrote before stays here. A
suggestion they accepted goes up as the Library's own ``accept``, which makes
the revision and closes the thread together.

When the Team plan the doc was shared under ends, it becomes a personal doc: no
build gate and no sync, what teammates wrote stays readable, and resubscribing
picks the same Library document back up. Only an entitlement the server issues
now, for the account and org that shared it, can say so (:func:`_note_ended`),
and only while that answer is recent and they are still signed in
(:func:`lapse_stands`).

When the Library can't confirm a review, approving is refused with a typed
reason (:func:`why_unconfirmed`) and the Approve is held until a background
pass hears from it (:func:`plans.settle_held_approval`). The account that
shared a plan that never had required reviewers or org rules may stop sharing
it instead (:func:`stop_sharing`); the Library hears at its next pass.

Calls raise ``RuntimeError`` with a readable reason, as ``brindle docs`` does.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import difflib
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from typing import Any, Protocol
from urllib.parse import urlencode
from uuid import uuid4

from brindle import doc_templates, plan_docs, plan_drafts, plan_progress, plans, visuals
from brindle.crdt import CrdtError
from brindle.db import DB
from brindle.plan_drafts import DraftReplica
from brindle.pro import analysis_docs as ad
from brindle.pro import license, review_policies
from brindle.redact import mask, mask_data
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

TEAM_FEATURE = "analysis_docs_team"
NO_FEATURE = "entitlement_required"     # the Library's refusal when the plan lacks a feature
TITLE_MAX = 200                         # the longest title the Library takes
LAPSE_GOOD_FOR = 300.0       # seconds the server's word that a Team plan ended lets work go with no gate
LAPSE_CHECK_AFTER = 120.0    # the background pass asks again once that word is this old
SCOPE_KINDS = ("group", "org")
# plan_shares.access_refused once reading the share's design found no document. A "not_found" an
# older client kept (from any 404) doesn't match: it stays refused until a read here answers again.
NOT_FOUND = review_policies.DESIGN_GONE
CLAIM_FOR = 60.0             # seconds a create or push in flight holds the plan; then it is presumed dead
# The plans whose create is running in this process now: a share of one of them
# waits for its answer, and never looks for the doc it is still making.
_creating: set[str] = set()
_creating_lock = threading.Lock()
# One opening (open_draft) or discard (discard_library_draft) of a plan's Library draft at a
# time in this process: a second waits for the first and then finds the draft as it left it.
_opening: dict[str, threading.Lock] = {}
_opening_lock = threading.Lock()
NOT_A_VERSION = "not_a_version"     # the Library's 409 for a sign-off on a revision that isn't its latest version
VERSION_KEYS = ("versions", "latest_version")   # a newer Library's design view: [{version, rev, frozen_at, by, state}]
WITHDRAWN = "withdrawn"             # a Library version's state once a reopen withdrew it and its sign-offs
FIRST_REVISION = 1           # what the Library numbers a new document's head
REVIEW = ("rev", "reviewers", "sign_offs", "pending_reviewers", "ready", "policy_reviewers", "pending_policies",
          "features")      # features: whether the Library offers live_restore (plan_docs.live_restore)
STATUSES = ("open", "resolved", "accepted", "rejected")
REVIEWER_GRANT = {"can_suggest": True, "can_comment": True}   # a reviewer must be able to answer
SENDING = "sending"          # plan_share_threads.status of a write sent, its answer not yet back (remote_id: -local)
# plan_share_threads.status of a refused write, and the outbox code it shows as (author_delivery).
REFUSED_CODES = {"refused_access": "forbidden", "refused_stale": "stale", "refused_firewall": ad.FIREWALL}
# A revision's text the Library refused for good (plan_shares.text_refused): the background pass posts
# the same text again only this long after, never every pass. A refusal of the text: the firewall's codeless
# 403 (analysis_docs.why_refused), or a 400, 413 or 422 that isn't an org rule's. Anything else (a stale head,
# the sign-in, an account's access, a timeout) keeps its own path.
REFUSED_WAIT = 3600.0
TEXT_REFUSALS = (400, 413, 422)
WAITING_ON_TEXT = "waiting_on_text"   # author_delivery: a thread whose text the Library refused, so it can't be placed
# What the person's change to a thread is called in the Library. Not an accept:
# that is sent only on the text it was made on (_send_revisions), or, on a
# live draft, as DRAFT_ACCEPT, whose text went with the draft's updates.
THREAD_ACTIONS = {("comment", "resolved"): "resolve", ("comment", "open"): "reopen",
                  ("suggestion", "rejected"): "reject"}
DRAFT_ACCEPT = {"action": "accept", "in_draft": True}   # mark it accepted; the Library applies no text
MAX_CURSOR = 512             # a pulled anchor's Loro cursor, base64
MAX_NAME = 200               # a pulled author's profile name
_TOKENS = re.compile(r"\w+|\W")   # words, and each other character: what changes carried over are made of
_WORD = re.compile(r"\w")
CONTEXT_WORDS = 2            # words either side a carried change must still have in the draft to be placed


class CreateInFlight(RuntimeError):
    """Another create of this plan's document holds its claim: it may yet
    land, so a share in the background asks again later."""


def link(db: DB, plan_id: str) -> dict | None:
    """The plan's row in ``plan_shares`` (``review`` decoded), or None."""
    row = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    return None if row is None else {**dict(row), "review": json.loads(row["review"])}


# A plan whose session is still here and whose plan is still being worked on.
_LIVE_PLAN = ("a.id IS NOT NULL AND a.dismissed_at IS NULL AND a.status!='done'"
              " AND p.state IN ('approved','open','redirected','writing')")
# Which of a document's shares stands for it: a live plan, then the newest. For a query over
# ``plan_shares s JOIN plans p ON p.id=s.plan_id LEFT JOIN agents a ON a.id=p.root_id``.
PLAN_SHARE_ORDER = f"CASE WHEN {_LIVE_PLAN} THEN 0 ELSE 1 END, p.created_at DESC, p.rowid DESC"


def plan_share_for_doc(conn, doc_id: str, owner: str | None, *, allow_retained: bool = False):
    """The ``plan_shares`` row (``s.*``) of the local plan that Library document
    ``doc_id`` stands for, shared by verified account ``owner``; None when there
    is none, ``owner`` is unknown, or the Library refused this account.

    Rebuilding a retained import gives the same document a new local plan, so
    a live plan is chosen first, then the newest. Without ``allow_retained`` a
    retained copy alone is no answer: relay updates belong to the plan being
    worked on. Refusal is checked after choosing, so it can't uncover an older copy."""
    if not owner:
        return None
    live = "" if allow_retained else f" AND {_LIVE_PLAN}"
    row = conn.execute(
        "SELECT s.* FROM plan_shares s JOIN plans p ON p.id=s.plan_id LEFT JOIN agents a ON a.id=p.root_id"
        f" WHERE s.doc_id=? AND s.owner=?{live}"
        f" ORDER BY {PLAN_SHARE_ORDER} LIMIT 1",
        (doc_id, owner)).fetchone()
    return None if row is None or row["access_refused"] else row


def _require_team(store):
    ent = ad.require_entitlement(store)
    if TEAM_FEATURE not in ent.features:
        raise ad.NotEntitled("Sharing a plan requires a Team plan.")
    return ent


def _path(doc_id: str, tail: str = "") -> str:
    return ad._doc_path(doc_id, f"/design{tail}")


def _shared(db: DB, plan_id: str, store) -> dict:
    """The plan's link, for the account that shared it and nobody else."""
    share = link(db, plan_id)
    if share is None or share["doc_id"] is None:
        raise RuntimeError("this plan hasn't been shared")
    _own(share, _require_team(store))
    return share


def _own(share: dict, ent) -> None:
    """Only the account that shared the plan, in the org it shared it from,
    acts on its share: the same person in another org reaches another
    Library. A share older than its org column is matched by account alone."""
    if share["owner"] != ent.sub:
        raise RuntimeError("this plan was shared from another brindle account: log in to that one")
    if share["org_id"] is not None and share["org_id"] != ent.org_id:
        raise RuntimeError(f"this plan was shared from your account in another organization: switch back to "
                           f"{share['org_id']} to change its share")


def restore_link(db: DB, p: dict) -> dict | None:
    """The active share of a plan to restore, if its cached review permits it."""
    share = link(db, p["id"])
    if share is None or lapse_stands(share, p):
        return None
    if not share["doc_id"]:
        raise ServiceError("stale", "The plan is still being shared. Read it again before restoring.", 409)
    review = share["review"] or {}
    plan_docs.require_revision_write(review.get("draft"), restoring_live=plan_docs.live_restore(review))
    return share


def _issued(client, store):
    """The entitlement the server issues now, verified with no grace, or None
    however that fails. What is stored can't prove a plan ended: it may be
    old, and going offline must not turn it into a way past a review."""
    from brindle import airgap
    from brindle.pro import auth

    if airgap.enabled():
        return None
    try:
        return auth.refresh(client, store)
    except Exception:  # noqa: BLE001 - offline, signed out, unverifiable: it proves nothing, so the gate stays
        log.debug("brindle: no fresh entitlement to check a shared plan against", exc_info=True)
        return None


def _ended_for(share_, ent) -> bool:
    """Whether verified entitlement ``ent`` is the account and org that shared
    the plan, without Team. Another account, or the same person in another
    org, says nothing about this one's plan; a share with no org on record
    can't match."""
    return TEAM_FEATURE not in ent.features and (ent.sub, ent.org_id) == (share_["owner"], share_["org_id"])


def _confirmed(share_) -> bool:
    """Whether the server said recently that the plan's Team plan has ended."""
    return share_["lapsed_at"] is not None and time.time() - share_["lapsed_at"] < LAPSE_GOOD_FOR


def lapse_stands(share_, p: dict) -> bool:
    """Whether a lapse on record lets plan ``p`` go without its gate now, which
    every look at the gate asks (plans._gate), so no path releases work on
    an old answer. It takes a recent confirmation from the server (a failed
    check withdraws it, and one nobody renews runs out) and that account and
    org still signed in, per the signed entitlement held here. A plan already
    building got there on a confirmation of its own, and has nothing to release."""
    if share_["lapsed_at"] is None:
        return False
    if p["state"] == "approved":
        return True
    if not _confirmed(share_):
        return False
    from brindle.pro import license

    try:
        ent = license.current(refresh=False)
    except Exception:  # noqa: BLE001 - nothing verified to go on: the gate stays
        return False
    return not ent.in_grace and _ended_for(share_, ent)


def _note_ended(db: DB, p: dict, ent) -> bool:
    """Record the server's latest word: whether ``ent`` (from :func:`_issued`,
    or None when it couldn't be had) says the Team plan behind a share has
    ended. It is an answer about an account and org, not one document, so it
    goes for ``p`` and every plan in review: anything short of ended withdraws
    an earlier confirmation, and those gates are back until the server says
    so again. Returns whether ``p``'s Team plan has ended."""
    rows = db.conn.execute("SELECT s.* FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                           " WHERE s.plan_id=? OR p.state IN ('open','redirected')", (p["id"],)).fetchall()
    now, verdicts = time.time(), [(r, ent is not None and _ended_for(r, ent)) for r in rows]
    with db.tx() as c:
        c.executemany("UPDATE plan_shares SET lapsed_at=? WHERE plan_id=?",
                      [(now if ended else None, r["plan_id"]) for r, ended in verdicts])
    for r, ended in verdicts:
        if ended != _confirmed(r):
            changed = plans.get(db, r["plan_id"])       # to say it changed: no acting in that session, so no lock
            plan_docs._changed(db, changed, changed["rev"])
    return any(ended for r, ended in verdicts if r["plan_id"] == p["id"])


def _team_active(db: DB, p: dict, store) -> None:
    """The Library answered this account about the plan: a lapse is over, and
    the org is on record for a share made before it was kept."""
    org_id = _require_team(store).org_id
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET org_id=? WHERE plan_id=? AND org_id IS NULL", (org_id, p["id"]))
        resumed = c.execute("UPDATE plan_shares SET lapsed_at=NULL WHERE plan_id=? AND lapsed_at IS NOT NULL",
                            (p["id"],)).rowcount
    if resumed:
        plan_docs._changed(db, p, p["rev"])


def _review_open(db: DB, p: dict) -> None:
    """Review closes once building starts: reviewers and sign-offs are settled. A plan that is as
    the code has it and was never built (plans.unbuildable) isn't building, so it stays open."""
    if p["state"] == "approved" and not plans.unbuildable(db, p):
        raise ServiceError("review_closed", "this plan is building, so its review is closed", 409)


STALE_REVIEWERS = "The reviewer list or its approvals changed. Check the current request before trying again."


PARTLY_CHANGED = ("This change stopped partway. Anyone you added has been asked too, and the person you were "
                  "replacing may still be an approver. Check the approvers in Share.")


def _stale_reviewers(p: dict) -> ServiceError:
    return ServiceError("stale", STALE_REVIEWERS, 409, rev=p["rev"])


def _expected_reviewers(raw: Any) -> list[dict]:
    if not isinstance(raw, list) or not all(
        isinstance(r, dict) and isinstance(r.get("sub"), str) and bool(r["sub"])
        and ("required" not in r or isinstance(r["required"], bool))
        for r in raw
    ):
        raise ServiceError("invalid", "expected_reviewers is a list of {sub, required}", 400)
    return [{"sub": r["sub"], "required": bool(r.get("required", True))} for r in raw]


def _roster_key(raw: Any) -> list[tuple[str, bool]] | None:
    if not isinstance(raw, list):
        return None
    out = []
    for r in raw:
        if not isinstance(r, dict) or not isinstance(r.get("sub"), str) or not r["sub"]:
            return None
        out.append((r["sub"], bool(r.get("required"))))
    return sorted(out)


def _want_reviewers(db: DB, p: dict, people: list[dict], *,
                    expected_key: list[tuple[str, bool]] | None = None) -> dict:
    """While the plan is a draft, which is quiet (plans.is_quiet), no reviewer is asked or told:
    keep the reviewers the person named (plan_shares.reviewers_wanted) for send_wanted_reviewers,
    which asks them once the person asks for approval. Nothing is kept when they are the
    Library's list already (none named on a new share): there is no one to ask. Returns the link."""
    with db.tx() as c:
        row = c.execute("SELECT reviewers_wanted, review FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        if expected_key is not None and (row is None or _roster_key(_wanted_in(row)) != expected_key):
            raise _stale_reviewers(p)
        wanted = None if row is not None and people == _listed(row["review"]) else json.dumps(people)
        c.execute("UPDATE plan_shares SET reviewers_wanted=? WHERE plan_id=?", (wanted, p["id"]))
    plan_docs._changed(db, p, p["rev"])
    return link(db, p["id"])


def want_reviewer(db: DB, p: dict, sub: str, required: bool | None, *, notify: bool = True) -> dict:
    """Name ``sub`` to sign off (``required``, or optional), or no longer (None), among the
    reviewers asked with the ask for approval: one change to the list, read and written in one
    transaction, so two people's changes never undo each other. Every change to one reviewer comes
    here, quiet or not (set_reviewer, the share panel's invite, sign-off and removal). On a quiet
    draft (plans.is_quiet) the list starts from the Library's. Once asked, the change has already
    gone to the Library, and the list is changed only while it is still owed (an ask whose send
    failed): send_wanted_reviewers must never ask someone removed since, nor drop someone added.
    ``notify``: tell open readers (an invite still being sent tells them once it settles). Returns
    the link."""
    quiet = plans.is_quiet(db, p["id"])
    with db.tx() as c:
        row = c.execute("SELECT reviewers_wanted, review FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        if row is not None and (quiet or row["reviewers_wanted"] is not None):
            listed = _listed(row["review"])
            named = json.loads(row["reviewers_wanted"]) if row["reviewers_wanted"] is not None else listed
            people = [r for r in named if r["sub"] != sub] + ([] if required is None else
                                                              [{"sub": sub, "required": bool(required)}])
            c.execute("UPDATE plan_shares SET reviewers_wanted=? WHERE plan_id=?",
                      (None if people == listed else json.dumps(people), p["id"]))
    if notify:
        plan_docs._changed(db, p, p["rev"])
    return link(db, p["id"])


def _listed(review: str | None) -> list[dict]:
    """The reviewers the Library's last answer (plan_shares.review) lists."""
    listed = json.loads(review or "{}").get("reviewers")
    return [{"sub": r["sub"], "required": bool(r.get("required"))} for r in listed or []
            if isinstance(r, dict) and isinstance(r.get("sub"), str)]


def _wanted(db: DB, p: dict) -> list[dict]:
    """The reviewers a change made on the draft starts from: the ones named on it so far,
    else the Library's list."""
    row = db.conn.execute("SELECT reviewers_wanted, review FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    return [] if row is None else _wanted_in(row)


def _wanted_in(share_) -> list[dict]:
    """:func:`_wanted` from the plan's share row, already read."""
    if share_["reviewers_wanted"] is not None:
        return json.loads(share_["reviewers_wanted"])
    return _listed(share_["review"])


def send_wanted_reviewers(db: DB, plan_id: str, *, client=None, store=None) -> bool:
    """Ask the reviewers named while the plan was a draft, once it no longer is (the person
    asked for approval). Returns whether they were asked; until then the gate waits on them,
    and the background pass (sync_open) tries again."""
    with plan_docs.revision_guard(db, plan_id):     # the list read here is the one sent
        row = db.conn.execute("SELECT reviewers_wanted, doc_id FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None or row["reviewers_wanted"] is None or row["doc_id"] is None or plans.is_quiet(db, plan_id):
            return False
        set_reviewers(db, plan_id, json.loads(row["reviewers_wanted"]), client=client, store=store)
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET reviewers_wanted=NULL WHERE plan_id=? AND reviewers_wanted=?",
                      (plan_id, row["reviewers_wanted"]))
        return True


def try_send_wanted_reviewers(db: DB, plan_id: str, *, client=None, store=None) -> bool:
    """send_wanted_reviewers for a caller that carries on without it: the quiet is over, and
    a failure (the Library unreachable) is logged, not raised: the gate waits on the
    reviewers meanwhile, and the background pass (sync_open) asks them."""
    try:
        return send_wanted_reviewers(db, plan_id, client=client, store=store)
    except Exception:  # noqa: BLE001 - asked later
        log.info("brindle: couldn't ask plan %s's reviewers yet", plan_id, exc_info=True)
        return False


_no_decision_section: set[str] = set()   # Library base URLs that refused Decision.section (422) this session
license._clear_hooks.append(_no_decision_section.clear)
_no_draft_route: set[str] = set()   # Library base URLs without POST /design/draft (an older server) this session
license._clear_hooks.append(_no_draft_route.clear)
_no_discard_route: set[str] = set()   # Library base URLs without DELETE /design/draft (an older server) this session
license._clear_hooks.append(_no_discard_route.clear)


def _server_key(client) -> str:
    return getattr(client, "base", "") or ""


def _content(rev: dict) -> dict:
    """A revision (or the Library's view of one) as the API's structured
    content: exactly its fields, because it refuses any others."""
    if not rev["sections"]:
        raise RuntimeError("a plan needs at least one ## section to be shared")
    return {
        "lede": rev["lede"],
        "sections": [{k: s.get(k) for k in ("id", "title", "kind", "markdown", "caption")} for s in rev["sections"]],
        "decisions": [{**{k: d.get(k) for k in ("id", "title", "mine", "challenge", "section")},
                       "options": [{"id": o["id"], "label": o["label"], "detail": o.get("detail"),
                                    "pros": o.get("pros") or [], "cons": o.get("cons") or [],
                                    "touches": o.get("touches") or []} for o in d["options"]]}
                      for d in rev["decisions"]],
        "split": [{"id": w["id"], "title": w["title"], "after": w.get("after") or [], "files": w.get("files") or [],
                   "test": w.get("test")} for w in rev["split"]],
        "ask": rev.get("ask"),
    }


def _without_section(content: dict) -> dict:
    return {**content, "decisions": [{k: v for k, v in d.items() if k != "section"} for d in content["decisions"]]}


def _payload(content: dict, client) -> dict:
    return _without_section(content) if _server_key(client) in _no_decision_section else content


def _refused_section(status: int, resp: dict, content: dict) -> bool:
    """Whether a 422 may be an older server rejecting Decision.section (extra='forbid')."""
    if status != 422 or not any("section" in d for d in content["decisions"]):
        return False
    detail = resp.get("detail")
    if isinstance(detail, list) and detail:
        return any(isinstance(e, dict) and (e.get("type") == "extra_forbidden" or "section" in (e.get("loc") or ()))
                   for e in detail)
    fields = resp.get("fields")
    if isinstance(fields, list) and fields:
        return any(isinstance(f, str) and (f in ("<unknown>", "design", "decisions") or "section" in f)
                   for f in fields)
    return True


def _comparable(view: dict) -> tuple[dict, bool]:
    """``view``'s structured content and whether it carries decision sections:
    an older Library omits ``section``, so comparisons ignore it too."""
    has = any(isinstance(d, dict) and "section" in d for d in view.get("decisions") or ())
    content = _content(view)
    return (content, True) if has else (_without_section(content), False)


def _same(rev: dict, theirs: dict, with_section: bool) -> bool:
    ours = mask_data(_content(rev))
    return (ours if with_section else _without_section(ours)) == theirs


def _scope(raw: Any) -> dict:
    if not isinstance(raw, dict) or raw.get("kind") not in SCOPE_KINDS or not isinstance(raw.get("id"), str):
        raise RuntimeError("share with a team or the org: {kind: group|org, id}")
    return {"kind": raw["kind"], "id": raw["id"]}


def _reviewers(raw: Any) -> list[dict]:
    """``[{sub, required?}]``: required unless it says otherwise."""
    if not isinstance(raw, list) or not all(isinstance(r, dict) and r.get("sub") and isinstance(r["sub"], str)
                                            for r in raw):
        raise RuntimeError("reviewers is a list of {sub, required?}")
    return [{"sub": r["sub"], "required": bool(r.get("required", True))} for r in raw]


def active_change_requests(view: dict, signed: dict[str, float]) -> list[int]:
    """The Library thread IDs of explicit requests still open on its current revision."""
    active = view.get("active_change_requests")
    if isinstance(active, list):
        return [thread for thread in active if type(thread) is int]
    # Older Library responses only carry timestamps, which cannot order ties.
    rev = view.get("rev")
    if type(rev) is not int or any(isinstance(r, dict) and r.get("rev") == rev and r.get("withdrawn")
                                   for r in view.get("revisions") or []):
        return []
    return [t["id"] for t in view.get("threads") or []
            if isinstance(t, dict) and type(t.get("id")) is int and t.get("kind") == "comment" and t.get("request") is True
            and t.get("status") == "open" and t.get("rev") == rev and isinstance(t.get("author"), str)
            and type(t.get("at")) in (int, float) and signed.get(t["author"], -1) <= t["at"]]


def earlier_feedback(thread: dict, view: dict) -> bool:
    """Only a known earlier Library revision rules out a current objection."""
    rev, head = thread.get("rev"), view.get("rev")
    return type(rev) is int and type(head) is int and 0 < rev < head


def _remember(db: DB, plan_id: str, view: dict, *, connection=None) -> bool:
    """Keep the review state the Library answered with. True if it changed."""
    kept = {k: view.get(k) for k in REVIEW}
    # A newer Library lists the design's versions (kept for good) and its latest; an older one sends
    # neither, and then nothing is kept of them, so nothing here reads them.
    kept.update({k: view[k] for k in VERSION_KEYS if k in view})
    kept["change_request_threads"] = active_change_requests(view, plans._signed(view))
    # Imported threads carry the local revision at import, which can be much later
    # than the Library revision the reviewer actually commented on.
    kept["earlier_threads"] = [t["id"] for t in view.get("threads") or []
                               if isinstance(t, dict) and type(t.get("id")) is int and earlier_feedback(t, view)]
    whole = plans._review_rows(kept) is not None        # only a whole answer takes back an access refusal
    with (db.tx() if connection is None else nullcontext(connection)) as c:
        share_ = c.execute("SELECT owner, remote_rev, local_rev, review FROM plan_shares WHERE plan_id=?",
                           (plan_id,)).fetchone()
        if share_ is not None:
            # A Library read can observe a freeze/reopen made in another window or on another
            # machine. Keep the observation time; the draft API doesn't provide an action time.
            old = json.loads(share_["review"] or "{}")
            draft = view.get("draft")
            if isinstance(draft, dict) and "frozen" in draft:
                kept["draft"] = {"frozen": draft["frozen"]}
                _observe_frozen(c, plan_id, share_, draft["frozen"], view.get("author"), time.time(),
                                view.get("versions"))
            elif "draft" in view and draft is None:
                kept["draft"] = None
            elif "draft" in old:
                kept["draft"] = old["draft"]
            # The ownership block's fields (plan_ownership): as the Library answered them, else as kept.
            from brindle import plan_parts
            from brindle.plan_ownership import OWNERSHIP_KEYS, older

            block = view.get("ownership")
            if older(block, old) or plan_parts.moves(old, block, share_["owner"]):
                # Read before a change of hands applied here, or parts came or left, which apply_ownership acts on.
                block = None        # what is kept stands
            if plan_parts.HERE in old:
                kept[plan_parts.HERE] = old[plan_parts.HERE]
            kept.update({k: block[k] if isinstance(block, dict) and k in block else old[k]
                         for k in OWNERSHIP_KEYS if (isinstance(block, dict) and k in block) or k in old})
            _record_signatures(c, plan_id, share_, view)
        review = json.dumps(kept, sort_keys=True)
        c.execute("UPDATE plan_shares SET unconfirmed=NULL, access_refused=CASE WHEN ? THEN NULL ELSE access_refused"
                  " END WHERE plan_id=?", (int(whole), plan_id))
        changed = c.execute("UPDATE plan_shares SET review=? WHERE plan_id=? AND review<>?",
                            (review, plan_id, review)).rowcount == 1
        if share_ is not None:
            from brindle.plan_ownership import follow_mark

            follow_mark(db, c, plan_id, old, kept, time.time())
        return changed


def numbered_versions(versions: Any) -> list[dict]:
    """Library approval numbers paired with revisions, including withdrawn numbers that stay reserved."""
    return [v for v in (versions if isinstance(versions, list) else [])
            if isinstance(v, dict) and type(v.get("version")) is int and type(v.get("rev")) is int]


def library_version(versions: Any, rev: Any) -> dict | None:
    """The newest Library version of revision ``rev``, including a retained withdrawn ask.

    A revision can be asked for again after a withdrawal, with a new approval number.
    """
    if not isinstance(versions, list) or type(rev) is not int:
        return None
    matches = (v for v in versions if isinstance(v, dict) and type(v.get("rev")) is int and v["rev"] == rev)
    return max(matches, key=lambda v: v["version"] if type(v.get("version")) is int else 0, default=None)


def approval_number(versions: Any, rev: int) -> int | None:
    """The Library's approval number for this exact revision, if it supplied one."""
    row = library_version(versions, rev)
    number = row.get("version") if row else None
    return number if type(number) is int and number > 0 else None


def _observe_frozen(c, plan_id: str, share_, frozen: Any, author: Any, at: float, versions: Any = None) -> None:
    old = json.loads(share_["review"] or "{}").get("draft")
    was = old.get("frozen") if isinstance(old, dict) else None
    if type(frozen) is int or (type(was) is int and frozen is None):
        version = frozen if type(frozen) is int else was
        kind = "freeze" if type(frozen) is int else "reopen"
        if kind == "reopen" and isinstance(versions, list):
            # A newer Library says what became of it: a new draft started on it (POST /design/draft)
            # leaves it a version with its sign-offs, which is no reopen; only one it lists withdrawn is.
            row = library_version(versions, was)
            if row is None or row.get("state") != WITHDRAWN:
                return
        author = author if isinstance(author, str) and author else share_["owner"]
        actor = plan_docs.PERSON if author == share_["owner"] else plan_docs.TEAMMATE + author
        plan_docs.record_event(c, plan_id, f"{kind}:{version}", kind, actor, at,
                               version=version, observed=True,
                               rev=share_["local_rev"] if version == share_["remote_rev"] else None)


def live_share(conn, doc_id: str, ent):
    """Only bind a relay update to a local plan in the verified account and organization."""
    if ent is None:
        return None
    row = plan_share_for_doc(conn, doc_id, ent.sub)
    return row if row is not None and row["org_id"] in (None, ent.org_id) else None


def remember_live_state(db: DB, doc_id: str, frozen: Any, author: str, at: float) -> None:
    """Archive a relay's freeze state, including reopening, at its ingestion boundary.

    Only the draft marker is kept in the review cache; the build gate's review fields stay
    as they were. Event keys are shared with confirmed local actions and sync observations.
    """
    if frozen is not None and type(frozen) is not int:
        return       # a refusal can say frozen without supplying a version number
    ent = signed_in()
    with db.tx() as c:
        row = live_share(c, doc_id, ent)
        if row is not None:
            _observe_frozen(c, row["plan_id"], row, frozen, author, at)
            review = json.loads(row["review"] or "{}")
            review["draft"] = {"frozen": frozen}
            c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), row["plan_id"]))


def _record_signatures(c, plan_id: str, share_, view: dict) -> None:
    for s in view.get("sign_offs") or []:
        if (isinstance(s, dict) and isinstance(s.get("sub"), str)
                and type(s.get("rev")) is int and type(s.get("at")) in (int, float)):
            actor = plan_docs.PERSON if s["sub"] == share_["owner"] else plan_docs.TEAMMATE + s["sub"]
            plan_docs.record_event(c, plan_id, f"signature:{s['rev']}:{s['sub']}:{s['at']}",
                                   "sign_off", actor, s["at"], version=s["rev"],
                                   rev=share_["local_rev"] if s["rev"] == share_["remote_rev"] else None)
    # The Library's durable request-changes events (never removed, so a resolved request stays), not the
    # review gate, which forgets a request once its thread is resolved or the revision approved over.
    for e in view.get("change_requests") or []:
        if (isinstance(e, dict) and isinstance(e.get("by"), str) and type(e.get("rev")) is int
                and type(e.get("thread")) is int and type(e.get("at")) in (int, float)):
            actor = plan_docs.PERSON if e["by"] == share_["owner"] else plan_docs.TEAMMATE + e["by"]
            plan_docs.record_event(c, plan_id, f"changes:{e['thread']}", "changes", actor, e["at"],
                                   rev=share_["local_rev"] if e["rev"] == share_["remote_rev"] else None)


def remember_live_review(db: DB, doc_id: str, view: dict) -> str | None:
    """Archive live signatures without changing the build gate's cache. Return the linked plan's ID."""
    ent = signed_in()
    with db.tx() as c:
        row = live_share(c, doc_id, ent)
        if row is not None:
            _record_signatures(c, row["plan_id"], row, view)
            return row["plan_id"]
    return None


def record_freeze(db: DB, doc_id: str, version: int, reopen: bool, at: float, *, plan_id: str | None = None,
                  by: str = plan_docs.PERSON, connection=None) -> None:
    """Keep an author's confirmed relay action on a locally held design: plan ``plan_id``'s,
    or, from the relay, which knows only the document, the signed-in account's live plan.

    Version numbers belong to the Library; they need not equal local revisions.
    """
    if type(version) is not int:
        return
    ent = None if plan_id is not None else signed_in()
    with (db.tx() if connection is None else nullcontext(connection)) as c:
        if plan_id is not None:
            row = c.execute("SELECT * FROM plan_shares WHERE plan_id=? AND doc_id=?", (plan_id, doc_id)).fetchone()
        else:
            row = live_share(c, doc_id, ent)
        if row is not None:
            kind = "reopen" if reopen else "freeze"
            plan_docs.record_event(c, row["plan_id"], f"{kind}:{version}", kind, by, at,
                                   version=version,
                                   rev=row["local_rev"] if row["remote_rev"] == version else None)
            review = json.loads(row["review"] or "{}")
            review["draft"] = {"frozen": None if reopen else version}
            c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), row["plan_id"]))


def _older_server(status: int, resp: dict) -> bool:
    """Whether a refusal of POST /design/draft says the route isn't there (a Library from before
    plan versions): a 405, or a 404 that names no error of the Library's own (a missing document
    is ``not_found``). Anything else is the Library's answer about this plan."""
    return status == 405 or (status == 404 and not resp.get("error"))


@contextmanager
def _draft_opening(db: DB, plan_id: str):
    """What open_draft and discard_library_draft start from: yields ``(plan, share row)`` while
    holding the plan's opening lock (one opening or discard per plan at a time), or None when
    the plan has nothing at the Library to open or discard (not shared, no live draft there, or
    its team lapsed)."""
    p = plan_docs._plan(db, plan_id)
    row = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (p["id"],)).fetchone()
    if row is None or lapse_stands(row, p) or not isinstance(json.loads(row["review"] or "{}").get("draft"), dict):
        yield None
        return
    with _opening_lock:
        gate = _opening.setdefault(p["id"], threading.Lock())
    with gate:
        yield p, row


def _set_draft_frozen(c, plan_id: str, frozen: int | None) -> None:
    """Record, in ``c``'s transaction, the Library revision the plan's live draft is frozen at
    (None: open for editing)."""
    share_ = c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    review = json.loads(share_["review"] or "{}")
    review["draft"] = {"frozen": frozen}
    c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), plan_id))


def open_draft(db: DB, plan_id: str, *, client=None, store=None, now: float | None = None,
               held: int | None = None, preserve_signoffs: bool = False) -> str | None:
    """A new draft started on a shared plan whose latest version is out for sign-off at the
    Library (plans.start_draft): its live draft opens for editing again. ``"draft"``: the
    Library started a new draft on the version (POST /design/draft), which keeps the version
    and its sign-offs. ``"reopened"``: a Library without that route reopened the version
    instead (POST /design/reopen, which withdraws its sign-offs), and is remembered as such for
    the process. With ``preserve_signoffs``, raise ``draft_unsupported`` instead of reopening.
    None when nothing at the Library needed opening (not shared, no live draft
    there, or its draft is open already). A failed call raises (the Library's refusal, or the
    network's): nothing is known opened, so the caller starts nothing. One opening per plan at
    a time: a second waits for the first, then finds the draft open. ``held``: a Library revision
    whose text the caller has found to be here already (default: the latest version's)."""
    with _draft_opening(db, plan_id) as got:
        if got is None:
            return None
        p, row = got
        client, store = ad._session(client, store)
        doc_id = row["doc_id"]
        draft = review_policies.ask(db, p, "GET", _path(doc_id, "/draft"), document=False, client=client, store=store)
        # Once unfrozen, the local replica overlays the approved text. Merge the
        # edits it missed while disconnected, including when another window opened it.
        # With no replica here, this makes one, so the draft's first edit goes into it.
        _take_snapshot(db, doc_id, draft)
        frozen = draft.get("frozen")
        if type(frozen) is not int:
            return None         # open already: another window or machine started this draft
        latest = db.latest_plan_version(p["id"])
        if held is None:
            from brindle import plan_as_built

            if plan_as_built.unsent_version(db.conn, p["id"], p["rev"]) is not None:
                # A draft opened now would hold the version before, and its sync would undo this one.
                raise ServiceError("unsent", "The updated plan hasn't reached the Library yet. Sync it, then try "
                                   "again.", 409, rev=p["rev"])
        if frozen != held and (latest is None or latest["library_rev"] != frozen):
            # A version frozen there that hasn't come in here: a draft opened on it would start from words
            # nobody here has read.
            raise ServiceError("stale", "The Library has a newer version of this plan. Read the plan again.", 409,
                               rev=p["rev"])
        at = time.time() if now is None else now
        if _server_key(client) not in _no_draft_route:
            body = {"rev": draft.get("rev") if type(draft.get("rev")) is int else frozen}
            status, got = ad._call("POST", _path(doc_id, "/draft"), body, client=client, store=store)
            if not _older_server(status, got):
                view = review_policies.checked(db, p, (status, got), body, document=False)
                with db.tx() as c:
                    # The version is still a version, sign-offs and all: no reopen is recorded for it.
                    _set_draft_frozen(c, p["id"], None)
                    if isinstance(view, dict) and type(view.get("rev")) is int:
                        _remember(db, p["id"], view, connection=c)
                return "draft"
            _no_draft_route.add(_server_key(client))
            log.info("brindle: the Library has no POST /design/draft")
        # An older Library: its reopen, as before plan versions, withdraws the version's sign-offs.
        if preserve_signoffs:
            raise ServiceError("draft_unsupported", "This Library can't open a draft without withdrawing the "
                               "version's sign-offs.", 409, rev=p["rev"])
        review_policies.ask(db, p, "POST", _path(doc_id, "/reopen"), {"rev": frozen}, document=False,
                            client=client, store=store)
        record_freeze(db, doc_id, frozen, True, at, plan_id=p["id"])
        return "reopened"


DISCARDED, KEPT_THERE = "discarded", "kept"


def discard_library_draft(db: DB, plan_id: str, *, client=None, store=None) -> str | None:
    """The person discards the draft of a shared plan (plans.discard_draft): the Library's live
    draft goes back to its latest version's text and state, sign-offs intact
    (DELETE /design/draft?rev=, the draft's head revision), before anything is discarded here. ``"discarded"``: the Library
    took its draft back (or had none open after a version). ``"kept"``: a Library without that
    route has no way to take its draft back, so it stays open there; remembered as such for the
    process. None when nothing at the Library needed discarding (not shared, no live draft
    there, or its draft is frozen already). A failed call raises (the Library's refusal, or the
    network's): nothing is known discarded, so the caller discards nothing. One opening or
    discard per plan at a time."""
    with _draft_opening(db, plan_id) as got:
        if got is None:
            return None
        p, row = got
        client, store = ad._session(client, store)
        if _server_key(client) in _no_discard_route:
            return KEPT_THERE
        doc_id = row["doc_id"]
        draft = review_policies.ask(db, p, "GET", _path(doc_id, "/draft"), document=False, client=client, store=store)
        if type(draft.get("frozen")) is int:
            with db.tx() as c:
                plan_drafts.retire(c, doc_id)   # discarded here: what was never sent goes with it
            return None         # frozen there: no draft open at the Library to take back
        if type(draft.get("rev")) is not int:
            raise ServiceError("upstream", "The Library didn't say which revision its draft is at.", 502)
        body = {"rev": draft["rev"]}          # the draft's head revision, sent as the query
        status, got = ad._call("DELETE", _path(doc_id, f"/draft?{urlencode(body)}"), client=client, store=store)
        if _older_server(status, got):
            _no_discard_route.add(_server_key(client))
            log.info("brindle: the Library has no DELETE /design/draft; plan %s's draft stays open there", p["id"])
            return KEPT_THERE
        view = review_policies.checked(db, p, (status, got), body, document=False)
        frozen = (view.get("draft") or {}).get("frozen") if isinstance(view.get("draft"), dict) else None
        if type(frozen) is not int:
            latest = db.latest_plan_version(p["id"])
            frozen = latest["library_rev"] if latest is not None else None
        with db.tx() as c:
            # The Library's draft is its version's text again, so the replica of the discarded one is
            # retired with its outbox: never merged with what the Library holds now, or sent to it.
            plan_drafts.retire(c, doc_id)
            # Its version is out for sign-off again, as it was before the draft: nothing is withdrawn.
            _set_draft_frozen(c, p["id"], frozen)
            if type(view.get("rev")) is int:
                _remember(db, p["id"], view, connection=c)
        return DISCARDED


def _grant(db: DB, p: dict, doc_id: str, reviewers: list[dict], permissions: dict | None, client, store) -> None:
    """Scope members start read-only, and ``PUT /permissions`` replaces the
    list: add to what is there, giving each reviewer the right to comment and
    suggest. A reviewer taken off the list keeps the grant."""
    held = review_policies.ask(db, p, "GET", _path(doc_id), document=True, design=True, client=client,
                               store=store).get("permissions") or {}
    grants = {**held, **(permissions or {})}
    for r in reviewers:
        grants[r["sub"]] = {"can_edit": False, **grants.get(r["sub"], {}), **REVIEWER_GRANT}
    if grants != held:
        review_policies.ask(db, p, "PUT", _path(doc_id, "/permissions"), {"permissions": grants},
                            document=False, client=client, store=store)


# -- sharing -----------------------------------------------------------------------------


def _claim_new(db: DB, plan_id: str, owner: str, org_id: str, now: float,
               checked: tuple | None = None) -> tuple[dict, bool | None]:
    """The plan's link, claimed if the Library has no document for it yet,
    so one plan never becomes two documents. A claim older than CLAIM_FOR is
    taken over, and the second value is True: that create may have reached
    the Library. A newer claim is still someone's create, or one whose answer
    never came (a timeout), which may yet commit: the second value is None,
    and a share may only look for the document it made, never make one.
    ``checked``: the :func:`_save_target` the share's checks passed, None for a share on a document the
    plan had (deleted since, if there is none now); nothing else is shared."""
    with db.tx() as c:
        resumed = c.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=? AND doc_id IS NULL AND claimed_at<?",
                            (now, plan_id, now - CLAIM_FOR)).rowcount == 1
        won = c.execute("INSERT OR IGNORE INTO plan_shares (plan_id, owner, org_id, claimed_at) VALUES (?,?,?,?)",
                        (plan_id, owner, org_id, now)).rowcount == 1
        share = link(db, plan_id)
        if share["doc_id"] is None:
            # A new approval may have arrived since the checks, or while the private upload was in flight.
            target = _save_target(db, plan_id)
            if target[0] is not None and checked != target:
                raise CreateInFlight("this plan changed while it was being shared: share it again")
            saved = _saved(db, plan_id)
            if saved is not None and saved["owner"] == owner:
                if ((saved["claimed_at"] is not None and saved["claimed_at"] >= now - CLAIM_FOR)
                        or (saved["library_doc_id"] and target[0] is not None
                            and not _holds_target(saved, target))):
                    raise CreateInFlight("the latest plan has not reached your Library yet")
    return share, (resumed if share["doc_id"] is not None or won or resumed else None)


def _find(owner: str, p: dict, client, store, *, design: bool = True) -> str | None:
    """The document an earlier create of this plan left in ``owner``'s
    Library, or None. Raises when the Library can't be asked: not knowing
    must never lead to a second document. ``design`` False also finds a
    copy that isn't a design (an earlier approval's record)."""
    query = urlencode({"scope_kind": "user", "scope_id": owner, "session": p["root_id"], "archived": "1",
                       **({"design": "true"} if design else {})})
    docs = ad.api("GET", f"/analysis-docs?{query}", client=client, store=store).get("docs") or []
    hits = [d for d in docs if (d.get("source") or {}).get("ref") == p["id"]]
    return min(hits, key=lambda d: d["created_at"])["doc_id"] if hits else None


def _linked(db: DB, claim: dict, doc_id: str, remote_rev: int, local_rev: int, *, saved: dict | None = None) -> str:
    """Link the plan to ``doc_id`` under ``claim`` (the row its share claimed).
    A share elsewhere that already linked this same doc keeps its link and the
    revisions synced since. A claim that was given up, taken over, or replaced
    meanwhile (another account's, or a link to another doc) stops the share
    here, before anything is granted on it. ``saved``: the revision and approval
    number the document holds (as a save's row keeps them), so no save sends that
    number again."""
    plan_id = claim["plan_id"]
    with db.tx() as c:
        mine = c.execute("UPDATE plan_shares SET doc_id=?, remote_rev=?, local_rev=?, claimed_at=NULL"
                         " WHERE plan_id=? AND doc_id IS NULL AND owner=? AND claimed_at IS ?",
                         (doc_id, remote_rev, local_rev, plan_id, claim["owner"], claim["claimed_at"])).rowcount
        if mine:
            c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (doc_id, plan_id))     # its one document
            if saved is not None:
                c.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev, local_version, accepted_version,"
                          " remote_rev) VALUES (?,?,?,?,?,?) ON CONFLICT (plan_id) DO UPDATE SET owner=excluded.owner,"
                          " local_rev=excluded.local_rev, local_version=excluded.local_version,"
                          " accepted_version=excluded.accepted_version, remote_rev=excluded.remote_rev,"
                          " claimed_at=NULL, refused_at=NULL",
                          (plan_id, claim["owner"], saved["local_rev"], saved["local_version"],
                           saved["accepted_version"], saved["remote_rev"]))
                _record_sent(c, plan_id, saved.get("sent_version"))
                number = saved.get("sent_version") or saved.get("number")
                if number is not None:
                    # The link the share's trigger made has no number: the document holds the revision under one.
                    c.execute("UPDATE plan_share_revs SET version=? WHERE plan_id=? AND doc_id=? AND local_rev=?",
                              (number, plan_id, doc_id, saved["local_rev"]))
            # Written before there was anyone to read it: linked to no Library thread, so it is never sent.
            c.execute("INSERT OR IGNORE INTO plan_share_threads (plan_id, remote_id, local_id, status)"
                      " SELECT plan_id, -id, id, status FROM plan_threads WHERE plan_id=?", (plan_id,))
    if not mine:
        now = link(db, plan_id)
        if now is None or now["owner"] != claim["owner"] or now["doc_id"] != doc_id:
            raise RuntimeError("this plan's share changed while it was being saved: share it again")
    return doc_id


def _acknowledged(db: DB, p: dict, cur: dict, doc_id: str, client, store) -> dict | None:
    """What the document an interrupted create left holds of this plan, when its head is ``cur``'s
    exact text (:func:`_held_save`): the revision, and the approval number the Library accepted for
    it, so a later save doesn't send that number again. None for anything else."""
    head = ad.api("GET", _path(doc_id), client=client, store=store)
    version = db.conn.execute("SELECT MAX(version) FROM plan_versions WHERE plan_id=? AND rev=?",
                              (p["id"], cur["rev"])).fetchone()[0]
    # An older Library took the text without its number, and lists none: the text alone is the save.
    numbered = version is not None and any(k in head for k in VERSION_KEYS)
    held = _held_save(db, p["id"], cur, version, {"plan_version": version} if numbered else {}, head)
    if held is None:
        return None
    return {"local_rev": cur["rev"], "local_version": version, "accepted_version": held["accepted_version"],
            "remote_rev": held["remote_rev"], "number": version if held["number"] == version else None}


def _create(db: DB, p: dict, claim: dict, cur: dict, content: dict, resumed: bool | None, client, store,
            folder: dict | None, version: int | None) -> str | None:
    """The plan's document in ``owner``'s Library: the one an interrupted
    create already made (at the revision it sent, the Library's first), else
    a new one. Only a refusal gives the claim up. When the outcome is unknown
    (no answer, or a server error) the row stays, for a later share to look.
    ``resumed`` None: another create holds the claim, so look and never make one.
    A plan saved privately (save_private) is shared as that same document.
    ``version``: the approval number the share's checks passed ``cur`` under.
    None when the document found holds other text than ``cur``: it is the plan's private save now."""
    owner = claim["owner"]
    kept = _saved(db, p["id"])
    doc_id = db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (p["id"],)).fetchone()[0]
    if kept is not None and kept["owner"] == owner and doc_id is not None:
        try:
            _file_in_repo(doc_id, folder, client, store)
            held = kept["local_rev"] is not None and kept["remote_rev"] is not None
            return _linked(db, claim, doc_id, kept["remote_rev"] if held else FIRST_REVISION,
                           kept["local_rev"] if held else claim["local_rev"])
        except Exception:
            # No create was attempted. Let private saves resume if we still own this claim.
            if resumed is not None:
                with db.tx() as c:
                    c.execute("DELETE FROM plan_shares WHERE plan_id=? AND owner=? AND claimed_at=? AND doc_id IS NULL",
                              (p["id"], owner, claim["claimed_at"]))
            raise
    # A private save whose create's answer never came (its claim still set) may have made the document.
    unsettled = kept is not None and kept["owner"] == owner and kept["claimed_at"] is not None
    found = _find(owner, p, client, store) if resumed is not False or unsettled else None
    if found is not None:
        _file_in_repo(found, folder, client, store)
        saved = _acknowledged(db, p, cur, found, client, store)
        if saved is None and to_save(db, p["id"]) is not None:
            _keep_private(db, claim, found)
            return None
        return _linked(db, claim, found, saved["remote_rev"] if saved else FIRST_REVISION,
                       saved["local_rev"] if saved else claim["local_rev"], saved=saved)
    if resumed is None:
        raise CreateInFlight("this plan is already being shared: its upload hasn't reached your Library yet")
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET local_rev=? WHERE plan_id=?", (cur["rev"], p["id"]))
    status, made, body = _post_new(p, owner, cur, content, client, store, version)
    if status == 200:
        _file_in_repo(made["id"], folder, client, store)
        return _linked(db, claim, made["id"], made["version"], cur["rev"],
                       saved={"local_rev": cur["rev"], "local_version": version, "remote_rev": made["version"],
                              "accepted_version": body["design"].get("plan_version"),
                              "sent_version": body["design"].get("plan_version")})
    if status < 500:
        with db.tx() as c:
            c.execute("DELETE FROM plan_shares WHERE plan_id=? AND doc_id IS NULL", (p["id"],))
    # A Refused (still a RuntimeError) so a share in the background can tell a refusal from no answer.
    raise ad.Refused.from_response(status, made, body)


def _keep_private(db: DB, claim: dict, doc_id: str) -> None:
    """Turn the share's ``claim`` into the plan's private save in ``doc_id``, whose head is unknown:
    what the share checked is saved there before anyone is let in."""
    with db.tx() as c:
        if c.execute("DELETE FROM plan_shares WHERE plan_id=? AND doc_id IS NULL AND owner=? AND claimed_at IS ?",
                     (claim["plan_id"], claim["owner"], claim["claimed_at"])).rowcount != 1:
            raise CreateInFlight("this plan is already being shared")
        c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (doc_id, claim["plan_id"]))
        c.execute("INSERT OR REPLACE INTO plan_library_saves (plan_id, owner) VALUES (?,?)",
                  (claim["plan_id"], claim["owner"]))


def _post_new(p: dict, owner: str, cur: dict, content: dict, client, store,
              version: int | None) -> tuple[int, dict, dict]:
    """Make the plan's document in ``owner``'s Library, private (scope user), holding revision
    ``cur``: ``(status, answer, body sent)``. An older server refusing Decision.section gets the
    text without it. The key of the plan's repository goes with it, so a teammate's Build finds
    their checkout of it (plan_ownership, F2)."""
    from brindle import plan_ownership

    repo_key = plan_ownership.share_repo_key(p, client=client, store=store)
    # The plan's own title: without it the Library names the doc by the text's first # heading, which a
    # plan's text (its lede and ## sections) seldom has, else by the plan's id.
    title = p["visual"].get("title") if isinstance(p.get("visual"), dict) else None
    body = {"scope": {"kind": "user", "id": owner}, "files": [{"name": f"plan-{p['id']}.md", "md": cur["markdown"]}],
            **({"title": title.strip()[:TITLE_MAX]} if isinstance(title, str) and title.strip() else {}),
            "source": {"kind": "goal", "ref": p["id"], "session": p["root_id"]}}
    # The key is an HMAC, which masking would take for a secret: sent beside the masked body, and only
    # when there is one.
    keys = {"keys": {"repo_key": repo_key}} if repo_key else {}

    def create(design: dict) -> tuple[int, dict]:
        return ad._call("POST", "/analysis-docs", {**body, "design": design}, client=client, store=store, **keys)

    status, made, sent = _write_design(create, content, client, version, creating=True)
    return status, made, {**body, "design": sent}


# -- saving every plan, private until shared ---------------------------------------------

SAVED_STATES = ("open", "redirected", "approved")   # the plans the Library keeps: a cancelled one never goes
VERSION_CONFLICT = "version_conflict"               # the Library uses this version's number for something else


def _saved(db: DB, plan_id: str) -> dict | None:
    """The plan's private save and the document it belongs to, or None."""
    row = db.conn.execute("SELECT s.*, p.library_doc_id FROM plan_library_saves s JOIN plans p ON p.id=s.plan_id"
                          " WHERE s.plan_id=?", (plan_id,)).fetchone()
    return None if row is None else dict(row)


def to_save(db: DB, plan_id: str) -> int | None:
    """The revision the plan's Library document should hold: its latest version's, else
    its draft's. None when there is nothing to save: a plan still being written, or one
    closed unapproved."""
    return _save_target(db, plan_id)[0]


def _save_target(db: DB, plan_id: str) -> tuple[int | None, int | None]:
    """Pick the revision and its approval number together, before any Library calls."""
    row = db.conn.execute("SELECT state, rev FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None or row["state"] not in SAVED_STATES:
        return None, None
    latest = db.latest_plan_version(plan_id)
    return (latest["rev"], latest["version"]) if latest is not None else (row["rev"] or None, None)


def _holds_target(save: Any, target: tuple[int | None, int | None]) -> bool:
    """Whether private save row ``save`` says the Library's head is ``target`` (:func:`_save_target`).
    Not while a save is under way, or after one whose outcome is unknown: that one may have landed."""
    return (save is not None and save["claimed_at"] is None and save["remote_rev"] is not None
            and (save["local_rev"], save["local_version"]) == target)


def _claim_save(db: DB, plan_id: str, owner: str, now: float, doc_id: str | None, target: tuple, *,
                sharing: bool = False) -> dict | None:
    """Claim the plan's private save for ``owner``: its save row with ``resumed`` (a claim
    taken over from a save presumed dead, whose create may have landed). None while
    another save holds it (it is respected, never doubled), or when another account's
    Library holds the plan's document. The background pass only saves plans whose workspace
    still exists; a share saves its plan whatever became of the workspace (``sharing``). None too
    when ``target`` (:func:`_save_target`) or the plan's document ``doc_id`` is no longer the one the
    save was chosen for: another save may have put a newer version there since."""
    with db.tx() as c:
        at = c.execute("SELECT library_doc_id FROM plans WHERE id=?", (plan_id,)).fetchone()
        if at is None or at[0] != doc_id or _save_target(db, plan_id) != target:
            return None
        # A workspace can disappear or a share can claim the plan after selection.
        guard = "" if sharing else " JOIN agents a ON a.id=p.root_id"
        if not c.execute(f"SELECT 1 FROM plans p{guard} WHERE p.id=?"
                         " AND NOT EXISTS (SELECT 1 FROM plan_shares WHERE plan_id=p.id)",
                         (plan_id,)).fetchone():
            return None
        row = c.execute("SELECT * FROM plan_library_saves WHERE plan_id=?", (plan_id,)).fetchone()
        # A previously saved plan without a document was explicitly removed from the Library.
        # Only a new share may create its replacement, even if deletion raced the background pass.
        if row is not None and row["local_rev"] is not None and not sharing and c.execute(
                "SELECT 1 FROM plans WHERE id=? AND library_doc_id IS NULL", (plan_id,)).fetchone():
            return None
        if row is None:
            c.execute("INSERT INTO plan_library_saves (plan_id, owner, claimed_at) VALUES (?,?,?)",
                      (plan_id, owner, now))
            return {"owner": owner, "local_rev": None, "remote_rev": None, "claimed_at": now, "resumed": False}
        if row["claimed_at"] is not None and row["claimed_at"] >= now - CLAIM_FOR:
            return None
        if row["owner"] != owner:
            doc_id = c.execute("SELECT library_doc_id FROM plans WHERE id=?", (plan_id,)).fetchone()[0]
            if doc_id is not None:
                return None
            row = {**dict(row), "local_rev": None, "remote_rev": None}  # nothing was made: this account's now
        c.execute("UPDATE plan_library_saves SET owner=?, local_rev=?, remote_rev=?, claimed_at=? WHERE plan_id=?",
                  (owner, row["local_rev"], row["remote_rev"], now, plan_id))
        return {**dict(row), "owner": owner, "claimed_at": now, "resumed": row["claimed_at"] is not None}


def _settle_save(db: DB, plan_id: str, claim: dict, *, doc_id: str | None = None, local_rev: Any = ...,
                 local_version: int | None = None, accepted_version: int | None = None, number: Any = None,
                 remote_rev: Any = ..., refused_at: float | None = None, previous: tuple | None = None,
                 sent: Any = None) -> None:
    """End the save ``claim`` holds, keeping what it learned. A claim taken over since keeps the row.
    ``number``: the Library's approval number for ``remote_rev`` itself. ``accepted_version`` is its
    latest, which an earlier revision can hold. ``sent``: the number an answered write from here gave it."""
    with db.tx() as c:
        mine = c.execute("UPDATE plan_library_saves SET claimed_at=NULL, refused_at=?,"
                         " local_rev=CASE WHEN ? THEN ? ELSE local_rev END,"
                         " local_version=CASE WHEN ? THEN ? ELSE local_version END,"
                         " accepted_version=CASE WHEN ? THEN ? ELSE accepted_version END,"
                         " remote_rev=CASE WHEN ? THEN ? ELSE remote_rev END WHERE plan_id=? AND claimed_at=?",
                         (refused_at, local_rev is not ..., None if local_rev is ... else local_rev,
                          local_rev is not ..., local_version,
                          local_rev is not ..., accepted_version,
                          remote_rev is not ..., None if remote_rev is ... else remote_rev,
                          plan_id, claim["claimed_at"])).rowcount
        if mine and doc_id is not None:
            c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (doc_id, plan_id))
        if mine:
            _record_sent(c, plan_id, sent)
        if mine and previous is not None:
            previous_doc, previous_local, previous_remote, previous_number = previous
            c.execute("INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev, version)"
                      " SELECT id, library_doc_id, ?, ?, ? FROM plans WHERE id=? AND library_doc_id=?"
                      " ON CONFLICT (plan_id, doc_id, local_rev) DO UPDATE SET remote_rev=excluded.remote_rev,"
                      " version=excluded.version", (previous_local, previous_remote, previous_number,
                                                   plan_id, previous_doc))
        if mine and local_rev is not ... and type(remote_rev) is int:
            # A version's own numbered revision stays its link when its text is saved again without one.
            c.execute("INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev, version)"
                      " SELECT id, library_doc_id, ?, ?, ? FROM plans WHERE id=? AND library_doc_id IS NOT NULL"
                      " ON CONFLICT (plan_id, doc_id, local_rev) DO UPDATE SET remote_rev=excluded.remote_rev,"
                      " version=excluded.version WHERE excluded.version IS NOT NULL OR plan_share_revs.version IS NULL",
                      (local_rev, remote_rev, number if number == local_version else None, plan_id))


def _record_sent(c, plan_id: str, number: Any) -> None:
    if type(number) is int:
        c.execute("INSERT OR IGNORE INTO plan_library_sent (plan_id, doc_id, version)"
                  " SELECT id, library_doc_id, ? FROM plans WHERE id=? AND library_doc_id IS NOT NULL",
                  (number, plan_id))


def library_location(client=None, store=None) -> str | None:
    """Where the person's Library is, read as plans' approval uploads read it
    (local_library.location: Settings › Library location, an enforced org or team value, else
    the plan's default): local_library.SERVER, LOCAL (on this Mac), or None when a read failed."""
    from brindle.pro import local_library

    client, store = ad._session(client, store)
    return local_library.location(store, fetch=lambda: ad.fetch_switches(client, store),
                                  learn=lambda: local_library.learn_group(client, store), unknown=None)


def _uploading_account(client, store):
    """The signed-in account whose plans go to its Library on brindle's servers, else None:
    signed out, air-gapped, no Library, the Library on this Mac (its local library keeps the
    plans, and nothing is owed), or a read failed (unknown: nothing goes up until it is read)."""
    from brindle.pro import local_library

    try:
        ent = ad.require_entitlement(store)
    except Exception:  # noqa: BLE001 - signed out, air-gapped or no Library: the plan stays here
        return None
    return ent if library_location(client, store) == local_library.SERVER else None


def saves_approval(db: DB, plan_id: str) -> bool:
    """Whether the plan's approval is recorded in its one Library document: the account's
    Library is on brindle's servers, so the background pass saves the approved version there
    (save_owed) and no separate approval record is made. Otherwise (on this Mac, signed out,
    no Library, or a read failed) plans._to_library keeps the approval record, as it always has."""
    try:
        client, store = ad._session(None, None)
        return _uploading_account(client, store) is not None
    except Exception:  # noqa: BLE001 - unknown: the approval record is kept the usual way
        log.info("brindle: couldn't tell where plan %s's approval goes", plan_id, exc_info=True)
        return False


def _release_interrupted_share(db: DB, plan_id: str, owner: str, doc_id: str, at: float) -> bool:
    """Only a known private copy rules out an unanswered create. Keep live claims."""
    with _creating_lock:
        if plan_id in _creating:
            return False
        with db.tx() as c:
            saved = _saved(db, plan_id)
            if not saved or saved["owner"] != owner or saved["library_doc_id"] != doc_id:
                return False
            return c.execute("DELETE FROM plan_shares WHERE plan_id=? AND owner=? AND doc_id IS NULL"
                             " AND claimed_at<?", (plan_id, owner, at - CLAIM_FOR)).rowcount == 1


def save_private(db: DB, plan_id: str, *, client=None, store=None, now: float | None = None,
                 account=None, sharing: bool = False, checked: tuple | None = None) -> str | None:
    """Save the plan's latest version (its draft before the first) to its one Library document
    (plans.library_doc_id), private (scope user): the document a share then opens to teammates
    (_create). A shared plan's document is kept by its sync, so it is only named here. The
    first save adopts the oldest document an earlier save or approval left for the plan, else
    makes one. Returns the doc id, or None while the save is owed: signed out, no Library on
    the account, the Library unreachable or refusing, or another save under way. With the
    Library on this Mac (or its location unread) nothing is uploaded. ``account``: the
    uploading account save_owed has read already. ``sharing``: a share waits on this save, so a
    version number the Library uses for something else is refused (``version_conflict``) instead of
    owed. Nothing here asks the person anything, so the background pass can call it.
    ``checked``: the :func:`_save_target` the share's checks passed; nothing else is uploaded."""
    at = time.time() if now is None else now
    doc_id = db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (plan_id,)).fetchone()
    if doc_id is None:
        raise ServiceError("not_found", "no such plan", 404)
    doc_id = doc_id[0]
    share_ = link(db, plan_id)
    if share_ is not None and share_["doc_id"] is not None:
        if doc_id != share_["doc_id"]:
            with db.tx() as c:
                c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (share_["doc_id"], plan_id))
        return share_["doc_id"]
    if share_ is not None:
        if doc_id is None or share_["claimed_at"] is None or share_["claimed_at"] >= at - CLAIM_FOR:
            return None
        if account is None:
            client, store = ad._session(client, store)
            account = _uploading_account(client, store)
        if account is None or not _release_interrupted_share(db, plan_id, account.sub, doc_id, at):
            return None
    if doc_id is not None and db.conn.execute("SELECT 1 FROM plan_unshares WHERE doc_id=?", (doc_id,)).fetchone():
        return None                 # its teams still read it until the pass unshares it: nothing goes in before
    want, version = _save_target(db, plan_id)
    if want is None:
        return doc_id
    if checked not in (None, (want, version)):
        return None                 # approved meanwhile: the share checks the newer one before it goes up
    saved = _saved(db, plan_id) if doc_id is not None else None
    if _holds_target(saved, (want, version)):
        # Background saves accept a legacy text-only copy. Before sharing, offer its number
        # again so an upgraded Library can count from the author's last approval.
        if not sharing or (version or 0) <= (saved["accepted_version"] or 0):
            return doc_id
    cur = plan_docs.revision(db, plan_id, want)
    try:
        content = _content(cur)
    except RuntimeError:
        return None                 # no ## section yet: the Library would refuse it; saved once it has one
    if account is None:
        client, store = ad._session(client, store)
        account = _uploading_account(client, store)
        if account is None:
            return None
    claim = _claim_save(db, plan_id, account.sub, at, doc_id, (want, version), sharing=sharing)
    if claim is None:
        return None
    p = plans.get(db, plan_id)
    if doc_id is None:
        try:
            # A failed lookup is unknown, never "none there": it must not lead to a second document.
            doc_id = _find(account.sub, p, client, store, design=False)
        except Exception:  # noqa: BLE001 - offline or refused: owed, and the next pass looks again
            log.info("brindle: couldn't look for plan %s in the Library", plan_id, exc_info=True)
            # A failed lookup cannot rule out a create whose reply was lost.
            if not claim["resumed"]:
                _settle_save(db, plan_id, claim)
            return None
        if doc_id is None:
            return _make(db, p, claim, cur, content, version, at, client, store, sharing=sharing)
        with db.tx() as c:          # adopted: its head is read before the save is posted on it
            c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (doc_id, plan_id))
        claim = {**claim, "remote_rev": None}
    try:
        return _post_saved(db, plan_id, doc_id, claim, cur, version, at, client, store, sharing=sharing)
    except ServiceError as e:
        if e.code != VERSION_CONFLICT or sharing:
            raise
        return None


def _make(db: DB, p: dict, claim: dict, cur: dict, content: dict, version: int | None, at: float,
          client, store, *, sharing: bool = False) -> str | None:
    """The plan's first save: its private document, made now. With no answer (or a server
    error) it may have landed, so the claim stays: once it is presumed dead, the next save
    looks for the document before making another. A refusal a share waits on (``sharing``) is
    raised as the share's own refusal."""
    try:
        status, made, body = _post_new(p, claim["owner"], cur, content, client, store, version)
    except Exception:  # noqa: BLE001 - no answer: unknown
        log.info("brindle: plan %s's save to the Library got no answer", p["id"], exc_info=True)
        return None
    if status == 200 and isinstance(made.get("id"), str):
        number = body["design"].get("plan_version")
        _settle_save(db, p["id"], claim, doc_id=made["id"], local_rev=cur["rev"], local_version=version,
                     accepted_version=number, number=number, sent=number, remote_rev=made.get("version"))
        return made["id"]
    if status < 500:
        log.info("brindle: the Library refused plan %s's save (HTTP %s)", p["id"], status)
        _settle_save(db, p["id"], claim, refused_at=at)
        if sharing and status != 200:
            raise ad.Refused.from_response(status, made, body)
    return None


def _holds_text(view: dict, rev: dict) -> bool:
    """Whether the design ``view`` holds local revision ``rev``'s exact text. Not when it can't be read."""
    try:
        return _same(rev, *_comparable(view))
    except (KeyError, TypeError, AttributeError, RuntimeError):
        return False


def _held_save(db: DB, plan_id: str, cur: dict, version: int | None, sent: dict, view: dict) -> dict | None:
    """What to settle the save ``sent`` with, when the Library's head (``view``) already is that
    save: it landed and its answer was lost, or the version was frozen while the plan was shared.
    The head must hold ``cur``'s exact text, and its approval number must be ``version``, or the
    Library's own for the frozen revision recorded with ``version`` here. A number ``sent``
    withdraws must be withdrawn there, with none after it but the one sent with it. None for
    anything else."""
    rev, versions, latest = view.get("rev"), view.get("versions"), view.get("latest_version")
    if type(rev) is not int or not _holds_text(view, cur):
        return None
    settled = {"accepted_version": latest if type(latest) is int else None, "number": None, "remote_rev": rev}
    withdrawn = sent.get("withdraw_plan_version")
    if withdrawn is not None:
        if not any(isinstance(v, dict) and v.get("version") == withdrawn and v.get("state") == WITHDRAWN
                   for v in (versions if isinstance(versions, list) else [])):
            return None
        if "plan_version" not in sent:
            return settled if latest is None or type(latest) is int and latest < withdrawn else None
    row = library_version(versions, rev)
    number = None if row is None or row.get("state") == WITHDRAWN else approval_number(versions, rev)
    if number is None:
        return settled if "plan_version" not in sent else None
    if number != latest:
        return None
    if number != version and not db.conn.execute(
            "SELECT 1 FROM plan_versions WHERE plan_id=? AND version=? AND rev=? AND library_rev=?",
            (plan_id, version, cur["rev"], rev)).fetchone():
        return None
    return {**settled, "number": number}


def _frozen_there(db: DB, plan_id: str, version: int | None, view: dict) -> bool:
    """Whether the design ``view`` lists ``version``, under that number, at the revision frozen for it
    while the plan was shared. Its number is not sent again when its text is saved over a later head."""
    row = db.conn.execute("SELECT library_rev FROM plan_versions WHERE plan_id=? AND version=?",
                          (plan_id, version)).fetchone()
    there = library_version(view.get("versions"), row["library_rev"]) if row else None
    return there is not None and there.get("version") == version and there.get("state") != WITHDRAWN


def _withdrawn_ask(db: DB, plan_id: str, claim: dict, head: dict | None) -> int | None:
    """The Library's latest approval number when the ask it stands for was withdrawn here since, else
    None. ``head``: the Library's design, read when the last save's outcome is unknown. Only a number an
    answered write from here gave this document is taken back: another computer on the account can write
    the same text under the same number, so a head read after a lost answer proves nothing."""
    live = {v["version"] for v in db.plan_versions(plan_id)}
    saved, known = claim.get("local_version"), claim.get("accepted_version")
    if saved is None or saved in live or known in live or not db.conn.execute(
            "SELECT 1 FROM plan_library_sent s JOIN plans p ON p.id=s.plan_id AND p.library_doc_id=s.doc_id"
            " WHERE s.plan_id=? AND s.version=?", (plan_id, known)).fetchone():
        return None                 # what it saved, or an earlier version the Library's number is for, stands
    if head is None or not isinstance(head.get("versions"), list):
        return known
    return known if head.get("latest_version") == known else None


def _post_saved(db: DB, plan_id: str, doc_id: str, claim: dict, cur: dict, version: int | None, at: float,
                client, store, *, sharing: bool = False) -> str | None:
    """Post revision ``cur`` to the plan's private document as its new head, unless a save whose
    answer never came put it there. An ask withdrawn here since the last save is withdrawn there in
    the same request, whether an earlier version's text returns or a newer ask replaces it.

    Text already saved from here, posted again only for its number, never goes over a head that
    holds other text than the one this machine wrote (``claim["remote_rev"]``)."""
    # A claim taken over is a save that died: it may have moved the head.
    base, head, held, previous = None if claim["resumed"] else claim["remote_rev"], None, None, None
    # A Library that saved the text without its number still needs a number-only write,
    # even if a previous attempt to send the number left the current head unknown.
    unconfirmed_number = version is not None and version > (claim.get("accepted_version") or 0)
    number_only = claim["local_rev"] == cur["rev"] and (
        claim.get("local_version") != version or unconfirmed_number or (sharing and base is not None)
    )

    def newer(view: dict) -> bool:
        return number_only and view.get("rev") != claim["remote_rev"] and not _holds_text(view, cur)

    def leave() -> None:
        # The row keeps the revision written from here, so it never names the newer head as this version.
        _settle_save(db, plan_id, claim, refused_at=at, previous=previous)
        if sharing:
            raise ServiceError("library_changed", "The Library's copy of this plan has changed since this computer "
                               "saved it, so it was left as it is. Contact support@pawdelta.com before sharing "
                               "this plan.", 409)

    left = False
    try:
        if base is None:
            head = ad.api("GET", _path(doc_id), client=client, store=store)
            base = head.get("rev")
            # The lost answer may belong to an earlier ask than the one now being saved.
            # Keep its link only if this document's numbered head is the exact local version.
            latest = head.get("latest_version")
            if type(latest) is int:
                row = db.conn.execute("SELECT rev FROM plan_versions WHERE plan_id=? AND version=?",
                                      (plan_id, latest)).fetchone()
                if row is not None:
                    prior = plan_docs.revision(db, plan_id, row["rev"])
                    match = _held_save(db, plan_id, prior, latest, {"plan_version": latest}, head)
                    if match is not None and match["number"] == latest:
                        previous = (doc_id, row["rev"], match["remote_rev"], latest)

        def write(body: dict) -> tuple[int, dict]:
            return ad._call("POST", _path(doc_id, "/revisions"), {"rev": base, **body}, client=client, store=store)

        withdraw = _withdrawn_ask(db, plan_id, claim, head)
        # The Library only accepts increasing numbers: an earlier version's text returns without one.
        # A number the Library has already accepted (the row's) is never sent again.
        known_number = claim.get("accepted_version") or 0
        if not sharing or version != claim.get("local_version"):
            known_number = max(claim.get("local_version") or 0, known_number)
        number = version if version is not None and version > known_number else None
        if head is not None:
            if _frozen_there(db, plan_id, version, head):
                number = None
            asked = {"withdraw_plan_version": withdraw, "plan_version": number}
            held = _held_save(db, plan_id, cur, version, {k: n for k, n in asked.items() if n is not None}, head)
        left = head is not None and held is None and newer(head)
        if held is None and not left:
            status, resp, sent = _write_design(write, _content(cur), client, number, withdraw=withdraw)
    except Exception:  # noqa: BLE001 - offline, or no answer: it may have landed, so the next pass reads the head
        log.info("brindle: couldn't save plan %s to the Library", plan_id, exc_info=True)
        _settle_save(db, plan_id, claim, remote_rev=None, previous=previous)
        return None
    if left:
        return leave()
    if held is not None:
        _settle_save(db, plan_id, claim, local_rev=cur["rev"], local_version=version, previous=previous, **held)
        return doc_id
    if status == 200:
        latest = sent.get("plan_version", resp.get("latest_version"))
        _settle_save(db, plan_id, claim, local_rev=cur["rev"], local_version=version,
                     accepted_version=latest if type(latest) is int else None, number=sent.get("plan_version"),
                     remote_rev=resp.get("rev"), previous=previous, sent=sent.get("plan_version"))
        return doc_id
    taken, frozen = 0, False
    if status == 409:
        try:
            view = ad.api("GET", _path(doc_id), client=client, store=store)
        except Exception:  # noqa: BLE001 - what the head holds is unknown: owed, and the next pass looks again
            log.info("brindle: couldn't read plan %s's Library head", plan_id, exc_info=True)
            _settle_save(db, plan_id, claim, remote_rev=None, previous=previous)
            return None
        held = _held_save(db, plan_id, cur, version, sent, view)
        if held is not None:
            _settle_save(db, plan_id, claim, local_rev=cur["rev"], local_version=version, previous=previous, **held)
            return doc_id
        if resp.get("error") in ("live_draft", "frozen"):
            _settle_save(db, plan_id, claim, remote_rev=None, refused_at=at, previous=previous)
            if sharing:
                draft = "frozen draft" if resp["error"] == "frozen" else "live draft"
                raise ServiceError(resp["error"], f"The Library has a {draft}. Your newer edits are saved only "
                                   "on this computer. Contact support@pawdelta.com to resolve the Library "
                                   "draft before sharing this plan.", 409)
            return None
        if newer(view):
            return leave()
        rows, frozen = view.get("versions"), _frozen_there(db, plan_id, version, view)
        taken = max((v["version"] for v in (rows if isinstance(rows, list) else [])
                     if isinstance(v, dict) and type(v.get("version")) is int), default=0)
    log.info("brindle: the Library refused plan %s's save (HTTP %s)", plan_id, status)
    # A stale head is read again by the next save. A conflicting approval number
    # cannot be fixed by changing the base revision.
    conflict = not frozen and sent.get("plan_version", taken + 1) <= taken
    stale_head = status == 409 and not conflict and (frozen or resp.get("error") != "stale_plan_version")
    _settle_save(db, plan_id, claim, remote_rev=None, refused_at=None if stale_head else at, previous=previous)
    if conflict:
        raise ServiceError(VERSION_CONFLICT, f"Version {version} of this plan doesn't match the copy in your Library, "
                           f"which is already at Version {taken}.", 409)
    if sharing and status != 409 and status < 500:
        raise ad.Refused.from_response(status, resp, sent)     # a share waits on this save: its refusal is the share's
    return None


def save_owed(db: DB, *, client=None, store=None, now: float | None = None) -> int:
    """Make every save a plan still owes (save_private), for the background pass. A save the
    Library refused waits REFUSED_WAIT before the next. One plan's failure doesn't stop the
    rest. With the Library on this Mac, or its location unread this pass, nothing is owed and
    nothing is sent: the next pass reads it again. Returns how many were saved."""
    at = time.time() if now is None else now
    done = 0
    account = ...                   # read once, and only when an unshared plan owes an upload
    rows = db.conn.execute(
        "SELECT p.id, p.library_doc_id, s.local_rev, s.local_version, s.remote_rev, s.claimed_at, s.refused_at,"
        " sh.doc_id AS shared FROM plans p JOIN agents a ON a.id=p.root_id"
        " LEFT JOIN plan_library_saves s ON s.plan_id=p.id LEFT JOIN plan_shares sh ON sh.plan_id=p.id"
        f" WHERE p.state IN ({','.join('?' * len(SAVED_STATES))})"
        " AND (sh.doc_id IS NOT NULL OR p.library_doc_id IS NOT NULL OR s.local_rev IS NULL)"
        # A document whose teams still read it until the pass unshares it waits: nothing goes in before.
        " AND NOT EXISTS (SELECT 1 FROM plan_unshares u WHERE u.doc_id=p.library_doc_id)"
        " ORDER BY p.created_at", SAVED_STATES).fetchall()
    for r in rows:
        if r["shared"] is not None:
            owed = r["library_doc_id"] != r["shared"]       # only named here: no upload
        else:
            target = _save_target(db, r["id"])
            owed = (target[0] is not None and (r["library_doc_id"] is None or not _holds_target(r, target))
                    and (r["refused_at"] is None or r["refused_at"] < at - REFUSED_WAIT))
        if not owed:
            continue
        try:
            if r["shared"] is None:
                if account is ...:
                    client, store = ad._session(client, store)
                    account = _uploading_account(client, store)
                if account is None:
                    continue
            done += save_private(db, r["id"], client=client, store=store, now=at,
                                 account=None if account is ... else account) is not None
        except Exception:  # noqa: BLE001 - it stays owed: the next pass saves it
            log.info("brindle: couldn't save plan %s to the Library", r["id"], exc_info=True)
    return done


def _file_in_repo(doc_id: str, folder: dict | None, client, store) -> None:
    if folder is not None:
        from brindle.pro import library_folders

        library_folders.move_doc(doc_id, "user", folder["scope"]["id"], folder["id"],
                                 api=lambda method, path, body=None: ad.api(method, path, body, client=client, store=store))


def ensure_doc(db: DB, p: dict, team: str | None, folder: Any, *, client, store, now: float | None = None) -> str:
    """The plan's Library document, saved there first if it has none: the
    upload a first share makes. ``team`` and ``folder`` choose the format
    the plan must meet (doc_templates.SHARE)."""
    from brindle.pro import library_folders

    # Validate the requested sharing scope before authorizing its Library writes.
    sections = plan_docs.current(db, p)["sections"]
    doc_templates.require(db, p["id"], doc_templates.SHARE, sections, team,
                          folder if isinstance(folder, dict) else None)
    ent = _require_team(store)
    destination = library_folders.plan_folder(
        db, ent.sub, p["visual"]["repo_root"], api=lambda method, path: ad.api(method, path, client=client, store=store),
    ) if folder is None and not (link(db, p["id"]) or {}).get("doc_id") else None
    if destination:
        doc_templates.require(db, p["id"], doc_templates.SHARE, sections, team, destination)
    # A newer draft stays local until sync. Start the share with the same
    # numbered revision that a private save would have uploaded.
    pending = link(db, p["id"])
    checked = None if (pending or {}).get("doc_id") else _save_target(db, p["id"])
    target = None if checked is None else checked[0]
    cur = plan_docs.revision(db, p["id"], target)
    if cur["sections"] != sections:      # whatever landed since ``p`` was read
        doc_templates.require(db, p["id"], doc_templates.SHARE, cur["sections"], team,
                              folder if isinstance(folder, dict) else destination)
    content = _content(cur)          # a plan the API would refuse takes no claim
    kept = _saved(db, p["id"])
    # A save claim with no document yet is a create whose answer never came: the save looks for what
    # it made. With a share's claim on the plan too, _create looks for it instead.
    if (kept and kept["owner"] == ent.sub and not (pending or {}).get("doc_id")
            and (kept["library_doc_id"] or (pending is None and kept["claimed_at"] is not None))):
        if db.conn.execute("SELECT 1 FROM plan_unshares WHERE doc_id=?", (kept["library_doc_id"],)).fetchone():
            raise CreateInFlight("this plan is still being unshared")
        if (save_private(db, p["id"], client=client, store=store, now=now, account=ent, sharing=True,
                         checked=checked) is None
                and _save_target(db, p["id"])[0] is not None):   # nothing to save: a cancelled plan's create
            if link(db, p["id"]) is not None:       # another share holds the plan, so no save was tried
                raise CreateInFlight("this plan is already being shared")
            raise CreateInFlight("the latest plan has not reached your Library yet")
    with plan_docs.revision_guard(db, p["id"]), _creating_lock:
        # First: a share refused because this process's create is still out must not touch its claim.
        if p["id"] in _creating:
            raise CreateInFlight("this plan is already being shared")
        row, resumed = _claim_new(db, p["id"], ent.sub, ent.org_id, time.time() if now is None else now, checked)
        _own(row, ent)
        if row["doc_id"]:
            return row["doc_id"]
        _creating.add(p["id"])
    try:
        made = _create(db, p, row, cur, content, resumed, client, store, destination,
                       None if checked is None else checked[1])
    finally:
        with _creating_lock:
            _creating.discard(p["id"])
    # An interrupted create left other text: saved privately first, then shared as that document.
    return made or ensure_doc(db, p, team, folder, client=client, store=store, now=now)


def _share_switch_off(e: Exception) -> bool:
    """A refusal of the share because a share switch is off (the Library names the switch), not
    because of the store switch or anything else."""
    return (isinstance(e, ad.Refused) and (e.status, e.code) == (403, "switch_off")
            and "share switch" in (e.reason or ""))


def _own_share_back_on(scope: dict, client, store) -> bool:
    """:func:`analysis_docs.own_switch_back_on` for a share to a team; False for any other scope, and
    when its settings or policy can't be read, so the share's own refusal is what the person sees."""
    from brindle.pro import auth

    if scope.get("kind") != "group":
        return False
    try:
        return ad.own_switch_back_on("share", scope["id"], client=client, store=store)
    except (RuntimeError, auth.AuthError):
        log.info("brindle: the person's share switch couldn't be turned back on", exc_info=True)
        return False


def _scope_exists(db: DB, p: dict, doc_id: str, scope: dict, client, store) -> bool | None:
    meta = review_policies.ask(db, p, "GET", ad._doc_path(doc_id), document=True, client=client, store=store)
    scopes = meta.get("scopes")
    if not isinstance(scopes, list):
        return None
    return any(isinstance(s, dict) and s.get("kind") == scope["kind"] and s.get("id") == scope["id"] for s in scopes)


def _doc_with_scope(db: DB, p: dict, scope: dict, client, store) -> str | None:
    """Find an existing scope on the plan's Library document."""
    current = link(db, p["id"])
    if not current or not current["doc_id"]:
        return None
    _own(current, _require_team(store))
    doc_id = current["doc_id"]
    return doc_id if _scope_exists(db, p, doc_id, scope, client, store) else None


def share(db: DB, plan_id: str, scope: Any, *, reviewers: Any = None, permissions: dict | None = None,
          access: str | None = None, only_if_exists: bool = False, folder: dict | None = None,
          client=None, store=None, now: float | None = None) -> dict | None:
    """Save the plan to the Library and share it with ``scope`` (a team or
    the org). Safe to run again: a plan keeps its one document, so this also
    adds a scope or finishes a share that failed partway. ``reviewers``:
    ``[{sub, required?}]``; ``permissions``: ``{sub: {can_edit, can_suggest,
    can_comment}}`` for other teammates; ``folder``: ``{scope, id}`` instead
    of the default ``Designs`` folder. ``access`` sets the scope's role. When
    omitted the Library keeps an existing role or defaults a new share to
    comment. A role-only update to an existing scope keeps the plan's format
    team. ``only_if_exists`` also prevents a stale role edit from sharing
    again if the scope is already gone. Returns the current link."""
    p = plan_docs._plan(db, plan_id)
    if reviewers is not None:
        _review_open(db, p)
    scope = _scope(scope)
    body: dict[str, Any] = {"scope": scope}
    if access is not None:
        if access not in ("view", "comment", "edit"):
            raise ServiceError("invalid", "access is view, comment or edit", 400)
        body["access"] = access
    team = scope["id"] if scope["kind"] == "group" else None
    client, store = ad._session(client, store)
    people = None if reviewers is None else _reviewers(reviewers)
    role_only = access is not None and people is None and not permissions and folder is None
    if only_if_exists and not role_only:
        raise ServiceError("invalid", "an update-only share needs a scope access change", 400)
    existing_doc = _doc_with_scope(db, p, scope, client, store) if role_only else None
    if existing_doc is not None:
        body["only_if_exists"] = True
    elif only_if_exists:
        return link(db, p["id"])
    doc_id = existing_doc or ensure_doc(db, p, team, folder, client=client, store=store, now=now)

    def send() -> None:
        try:
            review_policies.ask(db, p, "POST", ad._doc_path(doc_id, "/share"), body, document=False,
                                client=client, store=store)
        except ad.Refused as e:
            # The Library also reports concurrent design changes as conflicts. A confirmed
            # removal can complete quietly because the panel reloads access after the write.
            if existing_doc is None or (e.status, e.code) != (409, "conflict"):
                raise
            if _scope_exists(db, p, doc_id, scope, client, store) is not False:
                raise

    try:
        send()
    except ad.Refused as e:
        # The person's own share switch is off (moving their plans to this Mac turns it off) and it
        # alone refused this share: they just asked to share, so it goes back on and the share is asked
        # once more. Whenever that can't be established, nothing is written and the refusal stands.
        if not (_share_switch_off(e) and _own_share_back_on(scope, client, store)):
            raise
        send()
    if existing_doc is None:
        doc_templates.set_team(db, p["id"], team)  # new destination: its gates follow that team's format
    with plan_docs.revision_guard(db, p["id"]) if people is not None else nullcontext():
        if people is not None and plans.is_quiet(db, p["id"]):
            _want_reviewers(db, p, people)      # a draft is quiet: they are asked with the ask for approval
            people = None
        if people or permissions:
            _grant(db, p, doc_id, people or [], permissions, client, store)
        if people is not None:
            _remember(db, p["id"], review_policies.ask(db, p, "PUT", _path(doc_id, "/reviewers"), {"reviewers": people},
                                                       document=False, client=client, store=store))
            _sent_reviewers(db, p)
    if folder is not None:
        _remember(db, p["id"], review_policies.ask(db, p, "PUT", _path(doc_id, "/folder"), {"folder": folder},
                                                   document=False, client=client, store=store))
    return link(db, p["id"])


def set_reviewer(db: DB, plan_id: str, sub: str, required: bool | None, *, client=None, store=None) -> dict:
    """Update one reviewer and retain the Library's authoritative review state."""
    from urllib.parse import quote

    with plan_docs.revision_guard(db, plan_id):
        p = plan_docs._plan(db, plan_id)
        _review_open(db, p)
        if plans.is_quiet(db, p["id"]):
            return want_reviewer(db, p, sub, required)
        client, store = ad._session(client, store)
        doc_id = _shared(db, p["id"], store)["doc_id"]

        def call(method: str, tail: str, body: dict | None = None) -> dict:
            read = (method, tail) == ("GET", "")             # of the design itself
            return review_policies.ask(db, p, method, _path(doc_id, tail), body, document=read, design=read,
                                       client=client, store=store)

        view = (call("DELETE", f"/reviewers/{quote(sub, safe='')}") if required is None
                else ask_to_sign(call, sub, required))
        changed = _remember(db, p["id"], view)
        want_reviewer(db, p, sub, required, notify=False)       # a list still owed follows the change
        if changed:
            plan_docs._changed(db, p, p["rev"])
        return link(db, p["id"])


def ask_to_sign(call, sub: str, required: bool, check=None) -> dict:
    """Make ``sub`` a signer of the design, leaving their access as it is; the
    design view after. ``call(method, tail, body)`` asks under ``/design``.

    ``PUT /permissions/{sub}`` with ``{sign_off}`` keeps the access and gives
    a signer comment and suggest. A Library older than per-person access and
    sign-off (pawdelta-web #328) refuses that field (422 invalid_request), and
    its only way to give a signer comment is the legacy ``{role: "reviewer"}``,
    which also takes edit away. There an editor, who can already comment, is
    only added to the reviewer list, and anyone else gets the legacy grant,
    which raises them to comment. Their grant is read just before: on such a
    Library, edit given in between is lost, as with any client of its time.
    ``check`` is given that read, to refuse before anything is written."""
    from urllib.parse import quote

    person = quote(sub, safe="")
    try:
        return call("PUT", f"/permissions/{person}", {"sign_off": "required" if required else "optional"})
    except ad.Refused as e:
        if (e.status, e.code) != (422, "invalid_request"):
            raise
    current = call("GET", "")
    if check is not None:
        check(current)
    grant = (current.get("permissions") or {}).get(sub)
    if isinstance(grant, dict) and grant.get("can_edit"):
        return call("PUT", f"/reviewers/{person}", {"required": required})
    return call("PUT", f"/permissions/{person}", {"role": "reviewer", "required": required})


def _check_local_version(db: DB, p: dict, expected_version: int) -> dict:
    latest = db.latest_plan_version(p["id"])
    if latest is None or latest["version"] != expected_version or plans._draft_open(p, latest):
        raise _stale_reviewers(p)
    return latest


def _check_library_version(p: dict, share_: dict, latest: dict, view: dict) -> None:
    draft = view.get("draft")
    lib_rev = latest["library_rev"]
    if lib_rev is not None:
        if (isinstance(draft, dict) and draft.get("frozen") != lib_rev) or view.get("rev") != lib_rev:
            raise _stale_reviewers(p)
        row = library_version(view.get("versions"), lib_rev)
        if row is not None and row.get("state") == WITHDRAWN:
            raise _stale_reviewers(p)
    else:
        if share_["remote_rev"] is not None and view.get("rev") != share_["remote_rev"]:
            raise _stale_reviewers(p)
        if isinstance(draft, dict) and draft.get("frozen") is None:
            raise _stale_reviewers(p)


def set_reviewers(db: DB, plan_id: str, reviewers: Any, *,
                  expected_version: Any = None, expected_reviewers: Any = None,
                  client=None, store=None) -> dict:
    """Replace the required and optional reviewers of a shared plan. Returns the link.

    When ``expected_version`` or ``expected_reviewers`` is given, the current local
    version and live Library state must match before anything is granted, staged or
    written, and changes are applied per person (``ask_to_sign`` and ``DELETE
    /reviewers/{sub}``) so concurrent edits to other reviewers are not overwritten."""
    from urllib.parse import quote

    p = plan_docs._plan(db, plan_id)
    _review_open(db, p)
    people = _reviewers(reviewers)
    want_version = None if expected_version is None else plans._version_number(expected_version)
    want_key = None if expected_reviewers is None else _roster_key(_expected_reviewers(expected_reviewers))
    guarded = want_version is not None or want_key is not None
    # Exclusive when guarded: two windows replacing the same reviewer would each add theirs.
    with plan_docs.revision_guard(db, p["id"], withdrawing=guarded):
        p = plan_docs._plan(db, plan_id)
        _review_open(db, p)
        latest = _check_local_version(db, p, want_version) if want_version is not None else None
        if plans.is_quiet(db, p["id"]):
            if want_version is not None:
                raise _stale_reviewers(p)
            return _want_reviewers(db, p, people, expected_key=want_key)
        client, store = ad._session(client, store)
        share_ = _shared(db, p["id"], store)
        if share_["access_refused"] == NOT_FOUND:
            raise ServiceError("share_not_found", "the Library has no saved plan for this share, so its reviewers "
                               "can't be changed. Stop sharing and build, then share it again.", 409)
        if not guarded:
            _grant(db, p, share_["doc_id"], people, None, client, store)
            changed = _remember(db, p["id"], review_policies.ask(db, p, "PUT", _path(share_["doc_id"], "/reviewers"),
                                                                 {"reviewers": people}, document=False, client=client,
                                                                 store=store))
            _sent_reviewers(db, p)
            if changed:
                plan_docs._changed(db, p, p["rev"])
            return link(db, p["id"])

        doc_id = share_["doc_id"]

        def call(method: str, tail: str, body: dict | None = None) -> dict:
            read = (method, tail) == ("GET", "")
            return review_policies.ask(db, p, method, _path(doc_id, tail), body, document=read, design=read,
                                       client=client, store=store)

        view = call("GET", "")
        if want_version is not None:
            _check_library_version(p, share_, latest, view)
        current_key = _roster_key(view.get("reviewers"))
        if current_key is None or (want_key is not None and current_key != want_key):
            raise _stale_reviewers(p)

        # Re-check local state after the Library read: start_draft or build can land while GET is in flight.
        p = plan_docs._plan(db, plan_id)
        _review_open(db, p)
        if want_version is not None:
            _check_local_version(db, p, want_version)
        elif plans.is_quiet(db, p["id"]):
            raise _stale_reviewers(p)

        before = {sub: req for sub, req in current_key}
        after = {r["sub"]: r["required"] for r in people}
        to_set = [(sub, req) for sub, req in after.items() if before.get(sub) != req]
        to_remove = [sub for sub in before if sub not in after]

        def check_current(current: dict, removing: list[str]) -> None:
            """Before each write, the Library must still ask for the version the caller saw, and whoever is
            removed must still be waiting (an answer moves neither the roster nor the version)."""
            from brindle.pro import shared_reader

            if current.get("rev") != view.get("rev"):
                raise _stale_reviewers(p)
            if want_version is not None:
                _check_library_version(p, share_, latest, current)
            if not removing:
                return
            waiting = {r["sub"] for r in shared_reader._gate(current, share_["owner"])["reviewers"]
                       if r["status"] == plans.WAITING}
            if not waiting.issuperset(removing):
                raise _stale_reviewers(p)

        # Add/update before removing so a partial failure never leaves fewer required reviewers than expected.
        final_view = view
        try:
            for sub, required in to_set:
                check_current(final_view, to_remove)
                final_view = ask_to_sign(call, sub, required, lambda fresh: check_current(fresh, to_remove))
                want_reviewer(db, p, sub, required, notify=False)
            for i, sub in enumerate(to_remove):
                check_current(final_view, to_remove[i:])
                final_view = call("DELETE", f"/reviewers/{quote(sub, safe='')}")
                want_reviewer(db, p, sub, None, notify=False)
        except Exception as e:
            if final_view is view:
                raise
            if _remember(db, p["id"], final_view):
                plan_docs._changed(db, p, p["rev"])
            # Not undone: whoever was added may have answered by now.
            raise ServiceError("partly_changed", PARTLY_CHANGED, 409, rev=p["rev"]) from e
        if _remember(db, p["id"], final_view):
            plan_docs._changed(db, p, p["rev"])
        return link(db, p["id"])


def _sent_reviewers(db: DB, p: dict) -> None:
    """The whole reviewer list went to the Library: none named earlier is still owed."""
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET reviewers_wanted=NULL WHERE plan_id=?", (p["id"],))


# -- pulling what teammates wrote --------------------------------------------------------


def _author(sub: Any) -> str | None:
    return plan_docs.TEAMMATE + sub if isinstance(sub, str) and sub else None


def member_names(doc_id: str, *, client=None, store=None) -> dict[str, str] | None:
    """Use the share panel's directory, or return None when it is unavailable."""
    from brindle.pro import auth, credentials, shared_reader

    try:
        directory = shared_reader.people(doc_id, {}, client=client, store=store)
    except (RuntimeError, ValueError, auth.AuthError, credentials.CredentialError):
        return None
    return {p["id"]: p["display_name"].strip() or p["email"].strip() or "A teammate"
            for p in directory["people"]}


def _remember_names(db: DB, share_: dict, names: dict[str, str]) -> bool | None:
    """Return whether names changed, or None if the directory response was discarded."""
    plan_id, doc_id = share_["plan_id"], share_["doc_id"]
    with db.tx() as c:
        # A late directory response cannot clear work left by a newer sync.
        if not c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id=? AND names_pending IS ?",
                         (plan_id, doc_id, share_["names_pending"])).fetchone():
            return None
        before = c.total_changes
        c.executemany("INSERT INTO plan_teammate_names (plan_id, sub, name) VALUES (?,?,?)"
                      " ON CONFLICT(plan_id, sub) DO UPDATE SET name=excluded.name WHERE name<>excluded.name",
                      [(plan_id, sub, name) for sub, name in names.items()])
        for row in c.execute("SELECT id, author, author_name FROM plan_threads WHERE plan_id=? AND author LIKE ?",
                             (plan_id, plan_docs.TEAMMATE + "%")).fetchall():
            name = c.execute("SELECT name FROM plan_teammate_names WHERE plan_id=? AND sub=?",
                             (plan_id, row["author"][len(plan_docs.TEAMMATE):])).fetchone()
            label = name["name"] if name else row["author_name"] or "A teammate"
            if row["author_name"] != label:
                c.execute("UPDATE plan_threads SET author_name=? WHERE id=?", (label, row["id"]))
        changed = c.total_changes != before
        if share_["names_pending"] is not None:
            c.execute("UPDATE plan_shares SET names_pending=NULL WHERE plan_id=?", (plan_id,))
        return changed


def _when(at: Any, now: float) -> float:
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else now


def resolution(thread: dict) -> tuple[str | None, str | None, float | None]:
    if thread.get("kind") != "comment" or thread.get("status") != "resolved":
        return None, None, None
    by, at = thread.get("resolved_by"), thread.get("resolved_at")
    name = thread.get("resolved_by_name")
    return (by if isinstance(by, str) and by.strip() else None,
            (mask(name.strip()) or None) if isinstance(name, str) else None,
            float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None)


def written_name(raw: Any) -> str | None:
    """The author's profile name the Library sends on a thread or reply (absent on older ones)."""
    return (mask(raw.strip())[:MAX_NAME] or None) if isinstance(raw, str) else None


def _write_name(c, local_id: int, raw: Any) -> int:
    """Keep the Library's name on a teammate's row, also one pulled before it was sent."""
    name = written_name(raw)
    if name is None:
        return 0
    return c.execute("UPDATE plan_threads SET written_name=? WHERE id=? AND author LIKE ? AND written_name IS NOT ?",
                     (name, local_id, plan_docs.TEAMMATE + "%", name)).rowcount


def _coord(v: Any) -> bool:
    """A pin's x or y the way plan_docs._pin takes one: a finite number within MAX_COORD.
    The bound is checked before finiteness, so a huge integer can't overflow a float."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= plan_docs.MAX_COORD and math.isfinite(v)


def _anchor(raw: Any, cur: dict | None) -> dict | None:
    """A pulled anchor in the local shape, or None when it isn't one (a bad
    row would otherwise break reading the whole plan). The Library doesn't
    return an insertion point's context, so it is taken from ``cur``, the
    revision the Library's head holds (None when that isn't known). A point
    the Library couldn't place, or one with no ``cur``, gets no context, which
    leaves it detached here too rather than placed by an old offset."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if kind in ("diagram", "section") and isinstance(raw.get("section"), str):
        out = {"kind": kind, "section": raw["section"]}
        if kind == "diagram":       # the part of the figure the comment points at, and whether it still shows
            node = raw.get("node")      # checked as a local pin's node is: it can reach a supervisor's prompt
            if isinstance(node, str) and plan_docs.NODE_ID.fullmatch(node):
                out["node"] = node
            point = raw.get("point")
            if isinstance(point, dict) and set(point) == {"x", "y"} and all(_coord(point[k]) for k in ("x", "y")):
                out["point"] = {"x": float(point["x"]), "y": float(point["y"])}
                if isinstance(raw.get("src"), str):
                    out["src"] = raw["src"]     # the drawing the point was put on, to tell later if it changed
            out.update({flag: True for flag in ("removed", "changed") if raw.get(flag) is True})
        return out
    if kind == "decision" and isinstance(raw.get("decision"), str):
        return {"kind": kind, "decision": raw["decision"], "option": raw.get("option")}
    section, start, quote = raw.get("section"), raw.get("start"), raw.get("quote")
    if kind != "text" or not isinstance(section, str) or not isinstance(start, int) or not isinstance(quote, str):
        return None
    out = {"kind": "text", "section": section, "start": start, "end": start + len(quote), "quote": quote}
    if isinstance(raw.get("cursor"), str) and len(raw["cursor"]) <= MAX_CURSOR:
        out["cursor"] = raw["cursor"]       # made on the live draft: it follows the words there
    body = plan_docs._body(cur, section) if cur is not None and raw.get("state") != "detached" else None
    if not quote and body is not None:
        out.update(plan_docs._context(body, start))
    return out


def _insert(c, plan_id: str, remote_id: int, known: dict, *, parent: int | None, rev: int, kind: str,
            anchor: dict | None, author: str, text: str, after: str | None, status: str, at: float,
            resolved_by: str | None = None, resolved_by_name: str | None = None, resolved_at: float | None = None) -> int:
    local = int(c.execute(
        "INSERT INTO plan_threads (plan_id, parent_id, rev, kind, anchor, author, body, after, attachments, status,"
        " created_at, updated_at, resolved_by, resolved_by_name, resolved_at) VALUES (?,?,?,?,?,?,?,?,'[]',?,?,?,?,?,?)",
        (plan_id, parent, rev, kind, json.dumps(anchor) if anchor else None, author, text, after, status, at,
         at, resolved_by, resolved_by_name, resolved_at)).lastrowid)
    c.execute("INSERT INTO plan_share_threads (plan_id, remote_id, local_id, status) VALUES (?,?,?,?)",
              (plan_id, remote_id, local, status))
    known[remote_id] = {"local_id": local, "status": status}
    return local


def _pull_thread(c, plan_id: str, rev: int, cur: dict | None, known: dict, t: Any, now: float, owner: str) -> int:
    """Add a Library thread and its replies, once, or carry a change of its
    status. A change made here first (the person accepted the suggestion)
    stands until the Library's own status changes. Returns how many changed."""
    if not isinstance(t, dict) or not isinstance(t.get("id"), int):
        return 0
    rid, kind, status = t["id"], t.get("kind"), t.get("status")
    by, name, at = resolution(t)
    resolver = plan_docs.PERSON if by == owner else _author(by)
    changes, row = 0, known.get(rid)
    if row is not None:
        changes = _write_name(c, row["local_id"], t.get("author_name"))
    if row is None:
        anchor, author = _anchor(t.get("anchor"), cur), _author(t.get("author"))
        text, after = mask(t.get("text") or ""), mask(t.get("after"))
        if (kind not in ("comment", "suggestion") or status not in STATUSES or anchor is None or author is None
                or not isinstance(text, str) or (kind == "suggestion" and not isinstance(after, str))):
            log.info("shared doc thread %s skipped: not a thread this brindle reads", rid)
            return 0
        _insert(c, plan_id, rid, known, parent=None, rev=rev, kind=kind, anchor=anchor, author=author, text=text,
                after=after if kind == "suggestion" else None, status=status, at=_when(t.get("at"), now),
                resolved_by=resolver, resolved_by_name=name, resolved_at=at)
        changes, row = 1, known[rid]
        _write_name(c, row["local_id"], t.get("author_name"))
    elif row["status"] != status and status in STATUSES:
        c.execute("UPDATE plan_threads SET status=?, updated_at=?, resolved_by=?, resolved_by_name=?, resolved_at=? WHERE id=?",
                  (status, now, resolver, name, at, row["local_id"]))
        c.execute("UPDATE plan_share_threads SET status=? WHERE plan_id=? AND remote_id=?", (status, plan_id, rid))
        row["status"] = status
        changes += 1
    elif status == "resolved" and (resolver is not None or name is not None or at is not None):
        # Also fill in already-synced resolutions. A pending local reopen still stands.
        changes += c.execute(
            "UPDATE plan_threads SET resolved_by=?, resolved_by_name=?, resolved_at=? WHERE id=? AND status='resolved'"
            " AND (resolved_by IS NOT ? OR resolved_by_name IS NOT ? OR resolved_at IS NOT ?)",
            (resolver, name, at, row["local_id"], resolver, name, at),
        ).rowcount
    for r in t.get("replies") or []:
        author = _author(r.get("author")) if isinstance(r, dict) else None
        text = mask(r.get("text")) if author else None
        if author and isinstance(r.get("id"), int) and r["id"] not in known and isinstance(text, str) and text:
            local = _insert(c, plan_id, r["id"], known, parent=row["local_id"], rev=rev, kind="reply", anchor=None,
                            author=author, text=text, after=None, status="open", at=_when(r.get("at"), now))
            _write_name(c, local, r.get("author_name"))
            changes += 1
        elif author and isinstance(r.get("id"), int) and r["id"] in known:
            changes += _write_name(c, known[r["id"]]["local_id"], r.get("author_name"))
    from brindle.pro import doc_questions

    doc_questions.pull_flags(c, t, known)
    return changes


def _pull_votes(c, plan_id: str, owner: str, rev: int, decisions: list, now: float, remote_rev: object = None) -> int:
    """Make the teammates' votes the Library's current ones (it answers with
    the head revision's only, so a vote from an older revision goes). The
    owner's vote on a decision the person picked here is that pick coming back.
    ``remote_rev``: the Library revision these votes are on."""
    mine = {r["decision_id"] for r in c.execute("SELECT decision_id FROM plan_votes WHERE plan_id=? AND voter=?",
                                                (plan_id, plan_docs.PERSON))}
    wanted = {(d["id"], plan_docs.TEAMMATE + sub): option for d in decisions
              for option, subs in (d.get("votes") or {}).items() for sub in subs
              if sub != owner or d["id"] not in mine}
    pattern = plan_docs.TEAMMATE + "%"
    held = {(r["decision_id"], r["voter"]): r["option_id"] for r in c.execute(
        "SELECT decision_id, voter, option_id FROM plan_votes WHERE plan_id=? AND voter LIKE ?", (plan_id, pattern))}
    if held == wanted:
        return 0
    c.execute("DELETE FROM plan_votes WHERE plan_id=? AND voter LIKE ?", (plan_id, pattern))
    c.executemany("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at) VALUES (?,?,?,?,?,?)",
                  [(plan_id, d, voter, option, rev, now) for (d, voter), option in wanted.items()])
    # A teammate's new or changed pick goes on the plan's history, where the author sees who picked
    # what and when, after an approval too (a pick doesn't take one back: decisions stay the author's).
    # Votes are read before this sync's review is kept (_pull), so the review held now says who had
    # already approved: a pick they change since is marked as changed after it. Only an approval of
    # the revision these votes are on counts (one of r1 says nothing about a pick on r2). A pick and an
    # approval that arrive in the same sync can't be ordered, so that pick is recorded plainly.
    review = c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    kept = json.loads(review["review"] or "{}") if review is not None else {}
    approved = plans._signed(kept) if type(remote_rev) is int and kept.get("rev") == remote_rev else {}
    for (d, voter), option in wanted.items():
        if held.get((d, voter)) != option and visuals.OPTION_ID.fullmatch(d) and visuals.OPTION_ID.fullmatch(option):
            after = voter[len(plan_docs.TEAMMATE):] in approved
            plan_docs.record_event(c, plan_id, plan_docs.pick_key(d, option, voter, now, after=after), plan_docs.PICK,
                                   voter, now, rev=rev, version=remote_rev if type(remote_rev) is int else None)
    return 1


def _known(c, plan_id: str) -> dict:
    return {r["remote_id"]: {"local_id": r["local_id"], "status": r["status"]} for r in c.execute(
        "SELECT remote_id, local_id, status FROM plan_share_threads WHERE plan_id=?", (plan_id,))}


def _place(anchor: Any) -> tuple | None:
    """Where a thread is, in the terms both sides keep: anchored text can move
    between sections, so it is known by its quote."""
    if not isinstance(anchor, dict):
        return None
    where = anchor.get("quote") if anchor.get("kind") == "text" else anchor.get("section")
    return anchor.get("kind"), where, anchor.get("decision"), anchor.get("option")


def _link_own(c, plan_id: str, owner: str, known: dict, threads: Any) -> None:
    """Pair what the Library holds from this account with what was sent from
    here and not linked yet, oldest first, so it comes back as itself instead
    of as a teammate's, and an answer that was lost doesn't send it twice.
    Only a write actually sent can pair: the same words from this account
    elsewhere are another thread. Text is compared as sent, secrets masked.
    Linked local threads take the Library's creation time, so review gates
    compare their objections and sign-offs on the same clock."""
    waiting: dict[tuple, list[int]] = {}
    for r in c.execute("SELECT t.id, t.parent_id, t.kind, t.body, t.after, t.anchor, t.question FROM plan_threads t"
                       " JOIN plan_share_threads s ON s.plan_id=t.plan_id AND s.local_id=t.id"
                       " WHERE t.plan_id=? AND s.remote_id<0 AND s.status=? ORDER BY t.id", (plan_id, SENDING)):
        place = _place(json.loads(r["anchor"]) if r["anchor"] else None)
        # A reply goes up without its question flag (_send), so it pairs as a plain reply.
        asked = bool(r["question"]) and r["parent_id"] is None
        waiting.setdefault((r["parent_id"], r["kind"], mask(r["body"]), mask(r["after"]), place, asked), []).append(r["id"])

    def pair(remote_id: int, key: tuple, status: Any) -> None:
        if waiting.get(key) and remote_id not in known:
            local = waiting[key].pop(0)
            c.execute("DELETE FROM plan_share_threads WHERE plan_id=? AND remote_id=?", (plan_id, -local))
            c.execute("INSERT INTO plan_share_threads (plan_id, remote_id, local_id, status, delivered_at) "
                      "VALUES (?,?,?,?,?)", (plan_id, remote_id, local, status, time.time()))
            known[remote_id] = {"local_id": local, "status": status}

    for t in threads or []:
        if not isinstance(t, dict) or not isinstance(t.get("id"), int):
            continue
        if t.get("author") == owner:
            pair(t["id"], (None, t.get("kind"), t.get("text") or "", t.get("after"), _place(t.get("anchor")), bool(t.get("question"))),
                 t.get("status"))
        parent = known.get(t["id"])
        at = t.get("at")
        if parent and t.get("author") == owner and isinstance(at, (int, float)) and not isinstance(at, bool):
            c.execute("UPDATE plan_threads SET created_at=? WHERE id=? AND author=? AND created_at<>?",
                      (at, parent["local_id"], plan_docs.PERSON, at))
        for r in (t.get("replies") or []) if parent else []:
            if isinstance(r, dict) and isinstance(r.get("id"), int) and r.get("author") == owner:
                pair(r["id"], (parent["local_id"], "reply", r.get("text") or "", None, None, False), "open")


def _pull(db: DB, p: dict, share_: dict, view: dict, *, doc_id: str, owner: str) -> int:
    rev, now = share_["local_rev"], time.time()
    cur = plan_docs.revision(db, p["id"], rev) if view.get("rev") == share_["remote_rev"] else None
    changes = 0
    with db.tx() as c:
        current = c.execute("SELECT 1 FROM plan_shares s JOIN plans p ON p.id=s.plan_id WHERE p.id=? AND p.rev=?"
                            " AND s.doc_id=? AND s.owner=? AND s.local_rev=? AND s.remote_rev=?",
                            (p["id"], p["rev"], doc_id, owner, rev, share_["remote_rev"])).fetchone()
        if not current or view["rev"] < share_["remote_rev"]:
            raise ServiceError("stale", "A newer plan review arrived during sync.", 409)
        known = _known(c, p["id"])
        _link_own(c, p["id"], share_["owner"], known, view.get("threads"))
        for t in view.get("threads") or []:
            changes += _pull_thread(c, p["id"], rev, cur, known, t, now, owner)
        changes += _pull_votes(c, p["id"], share_["owner"], rev, view.get("decisions") or [], now, view.get("rev"))
        from brindle import plan_answers

        changes += plan_answers.pull(c, p["id"], share_["owner"], view, now)
        changes += _remember(db, p["id"], view, connection=c)
        if rev == p["rev"] and view["rev"] == share_["remote_rev"]:
            plans.withdraw_on_objection(c, p)
    return changes


def _anchors(view: dict, ours: dict | None) -> dict[str, str]:
    """Each decision's section anchor: the Library's when it carries one,
    else the one it has in ``ours`` (this plan's own revision), for an older
    Library that omits it."""
    out = {d["id"]: d["section"] for d in (ours or {}).get("decisions") or []
           if isinstance(d, dict) and isinstance(d.get("section"), str)}
    out.update({d["id"]: d["section"] for d in view.get("decisions") or []
                if isinstance(d, dict) and isinstance(d.get("id"), str) and isinstance(d.get("section"), str)})
    return out


def kept_text(field: str, text: str) -> str:
    """A revision's ``field`` ("lede", or "markdown" for a section's source) as an import of it from
    the Library keeps it (:func:`_readable`): secrets masked, line ends LF, no outer whitespace. Two
    texts that are the same in this form are the same text, whichever side holds them."""
    return plan_docs._body_text(mask_data({field: text})[field], field, math.inf).strip()


def _readable(view: dict, ours: dict | None = None) -> dict:
    """The Library's head as a revision of this plan: held to what a
    supervisor's proposal must be, because it is drawn and shown here, and
    with secrets masked. Each decision keeps its section anchor (from the
    view, else from ``ours``). Raises ``RuntimeError`` if it can't be one."""
    try:
        content = mask_data(_content(view))
        sections = plan_docs.parse_sections(content["sections"])
        lede = plan_docs._body_text(content["lede"], "the overview", plans.MAX_MARKDOWN).strip()
        anchors = _anchors(view, ours)
        decisions = plans._decisions([{**d, "section": anchors.get(d.get("id"))} for d in content["decisions"]],
                                     {s["id"] for s in sections})
        out = {"lede": lede, "sections": sections, "decisions": decisions,
               "split": plans._split(content["split"]), "ask": visuals._text(content["ask"], "ask", visuals.MAX_NOTE),
               "markdown": plan_docs.render(lede, sections)}
    except (ServiceError, KeyError, TypeError, AttributeError) as e:
        raise RuntimeError(f"the Library's r{view.get('rev')} can't be read here: {mask(str(e))}") from e
    if len(out["markdown"].encode("utf-8")) > plans.MAX_MARKDOWN:
        raise RuntimeError(f"the Library's r{view.get('rev')} is too big to read here")
    return out


def _require_share_head(c, plan_id: str, share_: dict) -> None:
    if not c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id=? AND owner=?"
                     " AND local_rev=? AND remote_rev=?", (plan_id, share_["doc_id"], share_["owner"],
                                                           share_["local_rev"], share_["remote_rev"])).fetchone():
        raise ServiceError("stale", "A newer plan review arrived during sync.", 409)


def _written_past(db: DB, plan_id: str, local_rev: int) -> bool:
    """Whether the plan has a stored revision past ``local_rev``, the one the Library holds, a
    discarded draft's aside."""
    return db.conn.execute("SELECT 1 FROM plan_revisions WHERE plan_id=? AND rev>? AND discarded_at IS NULL"
                           f" AND {plan_docs.REVISION}",
                           (plan_id, local_rev)).fetchone() is not None


def _unwritten_draft(db: DB, p: dict, share_: dict) -> bool:
    """Whether the plan's revision past the one the Library holds is only a new draft nobody has
    written in here (plans.start_draft: the next revision number over its version's own text,
    stored once it is first changed). Nothing changed here then, so the Library's head, where the
    draft was written, is the draft's text."""
    return (db.conn.execute("SELECT 1 FROM plan_history_events WHERE plan_id=? AND event_key=?",
                            (p["id"], f"{plan_docs.DRAFT}:{p['rev']}")).fetchone() is not None
            and not _written_past(db, p["id"], share_["local_rev"]))


def _import(db: DB, p: dict, share_: dict, view: dict) -> dict:
    """Take the Library's head as a new revision, when a teammate moved it and
    the plan hasn't changed here. Only an open plan changes: a redirected one
    is the supervisor's to revise and an approved one is building. Returns
    the share head this response actually established, so later work keeps
    the identity and revision of the document the Library answered about."""
    if view["rev"] < share_["remote_rev"]:
        raise ServiceError("stale", "A newer plan review arrived during sync.", 409)
    if view.get("rev") == share_["remote_rev"] or p["state"] != "open":
        return share_
    if share_["local_rev"] != p["rev"] and not _unwritten_draft(db, p, share_):
        return share_
    cur = plan_docs.revision(db, p["id"])
    if _same(cur, *_comparable(view)):       # moved, but the same text: nothing to read
        with db.tx() as c:
            if not c.execute("UPDATE plan_shares SET remote_rev=? WHERE plan_id=? AND doc_id=? AND owner=?"
                             " AND local_rev=? AND remote_rev=? AND EXISTS"
                             " (SELECT 1 FROM plans WHERE id=? AND rev=?)",
                             (view["rev"], p["id"], share_["doc_id"], share_["owner"], share_["local_rev"],
                              share_["remote_rev"], p["id"], p["rev"])).rowcount:
                raise ServiceError("stale", "A newer plan review arrived during sync.", 409)
        return {**share_, "remote_rev": view["rev"]}
    new = _readable(view, cur)
    before = {s["id"]: s for s in cur["sections"]}
    after = {s["id"]: s for s in new["sections"]}
    changed = [sid for sid in dict.fromkeys([*before, *after]) if before.get(sid) != after.get(sid)]
    changed += [field for field in ("lede", "decisions", "split", "ask") if cur[field] != new[field]]
    author, at = _author(view.get("author")) or plan_docs.TEAMMATE + "unknown", time.time()
    with db.tx() as c:
        _require_share_head(c, p["id"], share_)
        rev = db.next_plan_rev(c, p["id"])
        claimed = c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, updated_at=?"
                            " WHERE id=? AND rev=? AND state='open'",
                            (rev, new["markdown"], json.dumps(new["decisions"]), json.dumps(new["split"]), new["ask"],
                             at, p["id"], p["rev"])).rowcount == 1
        if claimed:
            plan_docs.keep(c, cur)
            plan_docs.insert_revision(c, p["id"], rev, author, "edit", new["lede"], new["sections"], new["markdown"],
                                      new["decisions"], new["split"], new["ask"], changed, at)
            c.execute("UPDATE plan_shares SET remote_rev=?, local_rev=? WHERE plan_id=?", (view["rev"], rev, p["id"]))
    if not claimed:
        raise ServiceError("stale", "The plan changed during sync.", 409)
    return {**share_, "local_rev": rev, "remote_rev": view["rev"]}


# -- sending what was done here -----------------------------------------------------------


class _Head:
    """The Library's head as this send knows it: every write is made on it,
    and answers with the whole view after it. A refusal by an org review
    rule is kept on the plan, whichever write it was. ``background``: the
    daemon's pass, which posts a text the Library refused for good only on
    its schedule (plan_shares.text_next_attempt, read against ``now``)."""

    def __init__(self, db: DB, p: dict, doc_id: str, view: dict, client, store, *, now: float | None = None,
                 background: bool = False):
        self.db, self.p, self.doc_id, self.view, self.client, self.store = db, p, doc_id, view, client, store
        self.now, self.background = time.time() if now is None else now, background
        self.refused = False            # the Library's latest verdict on a write here was an org rule's refusal
        self.text_refusal: ad.Refused | None = None     # its refusal of the text, told after the rest went

    @property
    def rev(self) -> Any:
        return self.view.get("rev")

    def write(self, tail: str, body: dict) -> tuple[int, dict]:
        status, resp = ad._call("POST", _path(self.doc_id, tail), {"rev": self.rev, **body},
                                client=self.client, store=self.store)
        if status == 200:
            self.view, self.refused = resp, False
            review_policies.seen(self.db, self.p, resp)
        else:
            review_policies.refused(self.db, self.p, resp, status, document=False)
            self.refused = (self.refused or resp.get("error") in review_policies.REFUSALS
                            or status in review_policies.ACCESS_REFUSED)
        return status, resp

    def send(self, tail: str, body: dict) -> bool:
        """A write that may be refused on its own (the text it names isn't on
        the Library's head, say): it stays unsent and the rest still go."""
        status, resp = self.write(tail, body)
        if status != 200:
            log.info("shared doc %s: %s refused (%s), kept for the next sync", self.doc_id, tail, resp.get("error"))
        return status == 200


def _landed(db: DB, plan_id: str, since: int, newest: int, view: dict) -> int | None:
    """Which local revision after ``since`` the Library's head holds, or None."""
    theirs, with_section = _comparable(view)
    return next((n for n in range(newest, since, -1)
                 if _same(plan_docs.revision(db, plan_id, n), theirs, with_section)), None)


def library_rev(db: DB, share: dict, local_rev: int) -> int | None:
    """The Library revision that holds local revision ``local_rev``, from the links publish, import and
    restore recorded (db.plan_share_revs; the share's current pair covers a link made before that table)."""
    if local_rev == share["local_rev"] and share["remote_rev"]:
        return share["remote_rev"]
    row = db.conn.execute("SELECT remote_rev FROM plan_share_revs WHERE plan_id=? AND doc_id=? AND local_rev=?",
                          (share["plan_id"], share["doc_id"], local_rev)).fetchone()
    return row["remote_rev"] if row else None


def _set_head(c, plan_id: str, remote_rev: int, local_rev: int) -> None:
    c.execute("UPDATE plan_shares SET remote_rev=?, local_rev=? WHERE plan_id=?", (remote_rev, local_rev, plan_id))


def _unsent(db: DB, plan_id: str) -> list:
    """The person's threads and replies with no Library thread yet, oldest
    first: never sent, or sent and the answer never came back. With them the
    supervisor's suggestions on the live draft (plan_docs.supervise, marked
    from_supervisor), which go up as the person's, their note naming the
    supervisor, and its answers to the person's questions, which go up as
    the asker's supervisor's (from_supervisor); its other threads stay here."""
    return db.conn.execute(
        "SELECT * FROM plan_threads WHERE plan_id=? AND (author=? OR (author=? AND from_supervisor=1 AND"
        " ((parent_id IS NULL AND kind='suggestion') OR (kind='reply' AND parent_id IN (SELECT id FROM"
        " plan_threads WHERE plan_id=? AND author=? AND question=1)))))"
        " AND id NOT IN (SELECT local_id FROM plan_share_threads"
        " WHERE plan_id=? AND NOT (remote_id<0 AND status=?)) ORDER BY id",
        (plan_id, plan_docs.PERSON, plan_docs.SUPERVISOR, plan_id, plan_docs.PERSON, plan_id, SENDING)).fetchall()


def _held(db: DB, plan_id: str, head: _Head) -> dict | None:
    """The plan's own revision the Library's head holds, when the head is the
    one the share last recorded (it may be older than the plan's newest, its
    text refused or not yet sent); None if the head moved without this plan."""
    share_ = link(db, plan_id)
    if share_["local_rev"] > 0 and head.rev == share_["remote_rev"]:
        return plan_docs.revision(db, plan_id, share_["local_rev"])
    return None


def _waits_on_text(row: Any, held: dict, on_text: set[int]) -> bool:
    """Whether unsent thread ``row`` can't go until the Library takes the
    plan's text: its words aren't in the revision the Library holds
    (``held``), it is an accepted suggestion (it goes with its revision), or
    it answers a thread that waits so (``on_text``)."""
    if row["parent_id"] is not None:
        return row["parent_id"] in on_text
    if row["kind"] == "suggestion" and row["status"] == "accepted":
        return True
    return row["anchor"] is not None and plan_docs._where(held, json.loads(row["anchor"]))["state"] == "detached"


def author_delivery(db: DB, plan_id: str) -> list[dict]:
    share = link(db, plan_id)
    if not share or not share["doc_id"]:
        return []
    now = time.time()
    sending = (share["claimed_at"] or 0) > now - CLAIM_FOR
    # While the Library refuses the plan's text, what can't be placed on the text it holds says so.
    held = (plan_docs.revision(db, plan_id, share["local_rev"])
            if share["text_refused"] is not None and share["local_rev"] > 0 else None)
    items, on_text = {}, set()
    for row in _unsent(db, plan_id):
        if held is not None and _waits_on_text(row, held, on_text):
            on_text.add(row["id"])
        if row["author"] == plan_docs.PERSON:
            items[row["id"]] = (row, WAITING_ON_TEXT if row["id"] in on_text else "waiting", None)
    for row in db.conn.execute(
            "SELECT t.id,t.kind,t.parent_id,s.status,s.remote_id FROM plan_share_threads s "
            "JOIN plan_threads t ON t.id=s.local_id WHERE s.plan_id=? AND t.author=? AND "
            "(s.delivered_at>? OR s.status IN ('sending','refused_access','refused_stale','refused_firewall'))",
            (plan_id, plan_docs.PERSON, now - 3)):
        state, code = "sent", None
        if row["status"] == SENDING:
            state = "sending" if sending else "waiting"
        elif row["status"].startswith("refused_"):
            state, code = "refused", REFUSED_CODES[row["status"]]
        items[row["id"]] = (row, state, code)
    return [{"client_id": f"local-{i}", "state": state, "code": code,
             "tail": "/suggestions" if row["kind"] == "suggestion" else "/comments",
             "body": {"thread_item": i, **({"parent": row["parent_id"]} if row["parent_id"] is not None else {})}}
            for i, (row, state, code) in items.items()]


def _refused_pin(status: int, resp: dict, anchor: dict) -> bool:
    """An older Library can reject the extra fields of a diagram pin."""
    fields = {"node", "point", "src"}
    if status != 422 or anchor.get("kind") != "diagram" or not fields.intersection(anchor):
        return False
    detail = resp.get("detail")
    if isinstance(detail, list) and detail:
        return any(isinstance(error, dict) and "anchor" in (error.get("loc") or ()) for error in detail)
    invalid = resp.get("fields")
    if resp.get("error") == "invalid_request" and invalid == ["<unknown>"]:
        return True
    if isinstance(invalid, list) and invalid:
        return any(isinstance(field, str) and (field in fields or field.split(".", 1)[0] == "anchor")
                   for field in invalid)
    return False


def _send_thread(db: DB, plan_id: str, owner: str, head: _Head, t: Any, on: dict, replica=None) -> None:
    """Make thread or reply ``t`` in the Library, placed by revision ``on``,
    or, on a live draft (``replica``), by the draft's text and the anchor's
    cursor, which goes with it. A suggestion already accepted in the draft
    goes as it was made: its words are gone, its cursor says where they were.
    Marked first, so an answer that never comes can be recognised later."""
    if t["parent_id"] is not None:
        parent = db.conn.execute("SELECT remote_id FROM plan_share_threads WHERE plan_id=? AND local_id=?"
                                 " AND remote_id>0", (plan_id, t["parent_id"])).fetchone()
        if parent is None:
            return
        tail, body = "/comments", {"parent": parent["remote_id"], "text": t["body"]}
        if t["author"] == plan_docs.SUPERVISOR:     # its answer to the person's question (_unsent)
            body["from_supervisor"] = True
    else:
        anchor = plan_docs._followed(replica, json.loads(t["anchor"]))
        gone = replica is not None and t["status"] == "accepted"
        where = dict(anchor, state="current") if gone else plan_docs._where(on, anchor)
        if where["state"] == "detached":
            return
        cursor = {"cursor": anchor["cursor"]} if replica is not None and anchor.get("cursor") else {}
        if t["kind"] == "comment":
            # _where drops a point pin's drawing digest; the Library must get it back, or it reads as changed
            digest = {"src": anchor["src"]} if anchor.get("point") and isinstance(anchor.get("src"), str) else {}
            anchor = {k: v for k, v in where.items()
                      if k not in ("state", "prefix", "suffix", "cursor", "removed", "changed")}
            tail, body = "/comments", {"anchor": {**anchor, **digest, **cursor}, "text": t["body"]}
        else:
            tail, body = "/suggestions", {"section": where["section"], "start": where["start"],
                                          "before": where["quote"], "after": t["after"], "text": t["body"], **cursor}
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO plan_share_threads (plan_id, remote_id, local_id, status) VALUES (?,?,?,?)",
                  (plan_id, -t["id"], t["id"], SENDING))
    if t["question"] and t["parent_id"] is None:     # a reply's question was asked of this machine's supervisor
        body["question"] = True
    status, resp = head.write(tail, body)
    pin = body.get("anchor", {})
    if _refused_pin(status, resp, pin):
        whole = {"kind": "diagram", "section": pin["section"]}
        status, resp = head.write(tail, {**body, "anchor": whole})
    with db.tx() as c:
        if status == 200:
            _link_own(c, plan_id, owner, _known(c, plan_id), head.view.get("threads"))
        elif status in (403, 409):
            why = ("refused_firewall" if ad.firewall_refused(status, resp)
                   else "refused_access" if status == 403 else "refused_stale")
            c.execute("UPDATE plan_share_threads SET status=? WHERE plan_id=? AND remote_id=?",
                      (why, plan_id, -t["id"]))
        elif status < 500:      # refused outright. After a server error it may have landed: the next pull will say
            c.execute("DELETE FROM plan_share_threads WHERE plan_id=? AND remote_id=?", (plan_id, -t["id"]))
    if status != 200:
        log.info("shared doc %s: %s refused (%s)", head.doc_id, tail, resp.get("error"))


def as_built_write(write, body: dict, **marks) -> tuple[int, dict]:
    """``write(body)`` for a version updated to match the code (brindle.plan_as_built): marked
    ``as_built``, so the Library tells its approvers and asks nobody. A Library that doesn't know the
    mark (422), or refuses it for this version (not_approved: a new review rule covers it, say),
    takes it as any other version, which its approvers are asked about. ``marks``: what only a
    Library that knows the mark takes, whichever way it is sent."""
    status, resp = write({**body, "as_built": True, **marks})
    if status == 422:
        return write(body)
    if status == 409 and resp.get("error") == "not_approved":
        return write({**body, **marks})
    return status, resp


def _refused_plan_version(resp: dict, creating: bool, field: str) -> bool:
    """Old Libraries expose only the top-level field, masking unknown names."""
    detail = resp.get("detail")
    if isinstance(detail, list) and detail:
        return any(isinstance(e, dict) and e.get("type") == "extra_forbidden"
                   and isinstance(e.get("loc"), list) and e["loc"][-1:] == [field] for e in detail)
    fields = (["design"], ["design.plan_version"], [field]) if creating else (["<unknown>"], [field])
    return resp.get("error") == "invalid_request" and resp.get("fields") in fields


def _write_design(write, content: dict, client, version: int | None, *, creating: bool = False,
                  withdraw: int | None = None) -> tuple[int, dict, dict]:
    # The withdrawal is the newer field, so a refusal that names neither drops it first.
    numbers = {"withdraw_plan_version": withdraw, "plan_version": version}
    sent = {**_payload(content, client), **{k: n for k, n in numbers.items() if type(n) is int and n > 0}}
    dropped_section = False
    while True:  # Each refusal can remove one optional field, in either order.
        status, resp = write(sent)
        field = next((k for k in numbers if status == 422 and k in sent and _refused_plan_version(resp, creating, k)),
                     None)
        if field is not None:
            sent = {k: v for k, v in sent.items() if k != field}
        elif _refused_section(status, resp, sent):
            sent = _without_section(sent)
            dropped_section = True
        else:
            break
    if dropped_section and status == 200:
        _no_decision_section.add(_server_key(client))
    return status, resp, sent


def _write_revision(write, content: dict, client) -> tuple[int, dict, dict]:
    return _write_design(lambda body: write("/revisions", body), _content(content), client, None)


def restore_revision(db: DB, p: dict, share: dict, old: dict, *, from_rev: int | None = None,
                     client=None, store=None) -> dict:
    """Publish the restored content on the confirmed Library head before changing the local plan.
    Into an open live draft it goes through ``POST /restore`` when the Library offers it."""
    client, store = ad._session(client, store)
    _own(share, _require_team(store))
    doc_id = share["doc_id"]
    view = review_policies.ask(db, p, "GET", _path(doc_id), document=True, design=True,
                               client=client, store=store)
    live = isinstance(view.get("draft"), dict) and from_rev is not None and plan_docs.live_restore(view)
    plan_docs.require_revision_write(view.get("draft"), restoring_live=live)
    if view["rev"] != share["remote_rev"] or share["local_rev"] != p["rev"]:
        raise ServiceError("stale", "The plan and Library must be in sync before restoring. Read the plan again.", 409)
    with db.snapshot() as c:
        current = plan_docs._plan(db, p["id"])
        plan_docs.require_draft(db, current)
        plan_docs._on_screen(current, p["rev"])
        _require_share_head(c, p["id"], share)
    head = _Head(db, p, doc_id, view, client, store)
    if live:
        # from_rev names a Library revision; ``from_rev`` here is this plan's own numbering.
        theirs = library_rev(db, share, from_rev)
        if theirs is None:
            raise ServiceError("not_in_library", f"r{from_rev} was never sent to the Library, so it can't be restored "
                               "into its live draft. Choose a revision the Library holds.", 409)
        status, result = head.write("/restore", {"from_rev": theirs})
        sent = {"from_rev": theirs}
    else:
        status, result, sent = _write_revision(head.write, old, client)
    if status == 409 and result.get("error") in ("frozen", "live_draft"):
        plan_docs.require_revision_write({"frozen": result["error"] == "frozen"})
    if status != 200:
        raise ad.Refused.from_response(status, result, {"rev": view["rev"], **sent})
    return result


def record_restore(db: DB, c, plan_id: str, share: dict, view: dict, rev: int) -> None:
    """Advance the share and its approval state in the transaction appending the local revision."""
    _require_share_head(c, plan_id, share)
    _set_head(c, plan_id, view["rev"], rev)
    _remember(db, plan_id, view, connection=c)


def clear_refusal(c, plan_id: str) -> None:
    """Forget, in ``c``'s transaction, that the Library refused this plan's text."""
    c.execute("UPDATE plan_shares SET text_refused=NULL, text_refused_code=NULL, text_refused_rev=NULL,"
              " text_next_attempt=NULL WHERE plan_id=? AND text_refused IS NOT NULL", (plan_id,))


def _refused_for_good(status: int, resp: dict) -> bool:
    """Whether the Library's answer to a revision refuses its text itself, so
    posting the same text again would only be refused again."""
    if status == 403:
        return ad.firewall_refused(status, resp)
    return status in TEXT_REFUSALS and resp.get("error") not in review_policies.REFUSALS


def _note_refused(db: DB, plan_id: str, head: _Head, rev: int, status: int, resp: dict, sent: dict) -> None:
    """Keep the Library's refusal of revision ``rev``'s text on the share, for
    the gate (plans._gate) and the background pass's schedule."""
    code = resp.get("error") if isinstance(resp.get("error"), str) else None
    size = len(json.dumps({"rev": head.rev, **sent}).encode())
    log.warning("shared doc %s: the Library refused r%s's text (%s%s, %d bytes); the background pass tries "
                "again in %ds", head.doc_id, rev, status, f" {code}" if code else "", size, REFUSED_WAIT)
    with db.tx() as c:
        was = c.execute("SELECT text_refused, text_refused_code, text_refused_rev FROM plan_shares WHERE plan_id=?",
                        (plan_id,)).fetchone()
        c.execute("UPDATE plan_shares SET text_refused=?, text_refused_code=?, text_refused_rev=?,"
                  " text_next_attempt=? WHERE plan_id=?",
                  (status, code, rev, head.now + REFUSED_WAIT, plan_id))
    if was is None or tuple(was) != (status, code, rev):
        plan_docs._changed(db, head.p, head.p["rev"])


def _send_revision(db: DB, plan_id: str, head: _Head, rev: int) -> bool:
    """Put local revision ``rev`` on the Library's head. False if it moved
    since the read, or if the Library refused the text for good (kept on the
    share: _note_refused), so what the person wrote still goes on the head."""
    content = plan_docs.revision(db, plan_id, rev)
    write = head.write
    if db.conn.execute("SELECT 1 FROM plan_versions WHERE plan_id=? AND rev=? AND as_built_commit IS NOT NULL",
                       (plan_id, rev)).fetchone():
        def write(tail: str, body: dict) -> tuple[int, dict]:
            return as_built_write(lambda b: head.write(tail, b), body)
    status, resp, sent = _write_revision(write, content, head.client)
    if status == 409 and resp.get("error") == "stale":
        head.view = {**head.view, "rev": resp.get("rev")}
        return False
    if _refused_for_good(status, resp):
        _note_refused(db, plan_id, head, rev, status, resp, sent)
        head.text_refusal = ad.Refused.from_response(status, resp, {"rev": head.rev, **sent})
        head.text_refusal.refused_text = True       # for plans._check_with_library
        return False
    if status != 200:
        raise ad.Refused.from_response(status, resp, {"rev": head.rev, **sent})
    with db.tx() as c:
        _set_head(c, plan_id, head.rev, rev)
        clear_refusal(c, plan_id)
    return True


def _pending_accepts(db: DB, plan_id: str, local_rev: int) -> list:
    """The suggestions accepted here in revisions after ``local_rev`` that the
    Library hasn't closed, oldest first, each with the revision it made."""
    return db.conn.execute(
        "SELECT r.rev AS made_rev, s.remote_id, t.* FROM plan_revisions r JOIN plan_threads t ON t.plan_id=r.plan_id"
        " AND t.updated_at=r.created_at AND t.kind='suggestion' AND t.status='accepted'"
        " LEFT JOIN plan_share_threads s ON s.plan_id=t.plan_id AND s.local_id=t.id AND s.remote_id>0"
        " WHERE r.plan_id=? AND r.source='suggestion' AND r.rev>? AND (s.remote_id IS NULL OR s.status='open')"
        " AND t.id NOT IN (SELECT local_id FROM plan_share_threads WHERE plan_id=? AND remote_id<0 AND status<>?)"
        " ORDER BY r.rev", (plan_id, local_rev, plan_id, SENDING)).fetchall()


def _send_revisions(db: DB, plan_id: str, owner: str, head: _Head, newest: int) -> bool:
    """Bring the Library's head up to revision ``newest``, in as few revisions
    as the suggestions accepted here allow. Each acceptance is replayed on
    the exact text it was made on: the revision before it goes up first if
    the head doesn't hold it, the suggestion is made there if it never went
    up, and the Library's own accept then makes the revision and closes the
    thread. It can't be sent later (on text already holding the change it
    would apply it again, and ``resolve`` is refused on a suggestion), so a
    step that fails stops the rest (raised) and the text waits for it.
    Returns whether the head holds a new revision from here."""
    local, moved = link(db, plan_id)["local_rev"], False
    for t in _pending_accepts(db, plan_id, local):
        before = t["made_rev"] - 1
        if local != before:
            if not _send_revision(db, plan_id, head, before):
                return moved
            local, moved = before, True
        remote = t["remote_id"]
        if remote is None:
            _send_thread(db, plan_id, owner, head, t, plan_docs.revision(db, plan_id, before))
            found = db.conn.execute("SELECT remote_id FROM plan_share_threads WHERE plan_id=? AND local_id=?"
                                    " AND remote_id>0", (plan_id, t["id"])).fetchone()
            if found is None:
                raise RuntimeError(f"the Library didn't take a suggestion accepted here, so r{newest} wasn't sent")
            remote = found["remote_id"]
        status, resp = head.write(f"/threads/{remote}", {"action": "accept"})
        if status != 200:
            raise ad.Refused.from_response(
                status, resp, {"rev": head.rev, "action": "accept"},
                message=f"the Library refused an accepted suggestion ({resp.get('error') or status}), "
                        f"so r{newest} wasn't sent")
        moved = True
        local = _landed(db, plan_id, before, t["made_rev"], head.view) or local
        with db.tx() as c:
            c.execute("UPDATE plan_share_threads SET status='accepted' WHERE plan_id=? AND remote_id=?",
                      (plan_id, remote))
            _set_head(c, plan_id, head.rev, local)
    if local == newest:
        return moved
    return _send_revision(db, plan_id, head, newest) or moved


def _send_text(db: DB, plan_id: str, head: _Head) -> bool:
    """Bring the Library's head up to the plan's newest revision, on the head
    this plan last saw. If the head moved without this plan it is left alone:
    that is the gate's ``conflict`` (or a redirected plan's text, which isn't
    imported). Returns whether the head holds a new revision from here."""
    share_, cur = link(db, plan_id), plan_docs.revision(db, plan_id)
    moved = False
    if head.rev != share_["remote_rev"]:
        # Equal text can't prove an acceptance happened (a later revision may repeat an earlier one's
        # words), but the Library's thread status can: never read the head as past one it hasn't closed.
        pending = _pending_accepts(db, plan_id, share_["local_rev"])
        ceiling = pending[0]["made_rev"] - 1 if pending else cur["rev"]
        held = _landed(db, plan_id, share_["local_rev"], ceiling, head.view)
        if held is None:
            return False
        with db.tx() as c:        # an earlier send landed and only its answer was lost
            _set_head(c, plan_id, head.rev, held)
            if held == cur["rev"]:
                clear_refusal(c, plan_id)
        share_, moved = link(db, plan_id), True
    if share_["local_rev"] == cur["rev"]:
        return moved
    if head.background and share_["text_next_attempt"] is not None and share_["text_next_attempt"] > head.now:
        return moved        # the Library refused this text for good: the background pass waits its turn
    return _send_revisions(db, plan_id, share_["owner"], head, cur["rev"]) or moved


def _relayed(acked: dict | None, t: Any) -> bool:
    """Whether the relay holds the draft text thread ``t`` stands on: it took
    the draft this sync, and ``t`` was as it is now before the draft was read
    (``acked``), so an edit or an accept made since waits for the next."""
    return acked is not None and acked.get(t["id"]) == t["status"]


def _send_threads(db: DB, plan_id: str, owner: str, head: _Head, replica=None, acked: dict | None = None) -> None:
    """Send the person's new comments, suggestions and replies, whatever has
    happened to them since: a thread closed before its first send goes up,
    then _send_actions closes it. A reply waits for its thread to be in the
    Library (a supervisor's never will be). An accepted suggestion goes up
    with its revision (_send_revisions), never here on text that holds it;
    on a live draft (``replica``) it goes up here too, and is then marked
    accepted (_send_actions), its text having gone with the draft. A thread
    on the draft's text (it has a cursor) goes only once the relay has that
    text (_relayed). Without a draft each is placed on the text the
    Library's head holds (_held): one whose words aren't there waits for it."""
    if replica is None:
        cur = _held(db, plan_id, head) or plan_docs.revision(db, plan_id)
    else:
        cur = plan_docs.current(db, plans._row(db, plan_id), replica)
    for t in _unsent(db, plan_id):
        if replica is None and t["status"] == "accepted":
            continue
        on_draft = replica is not None and t["anchor"] is not None and (
            t["status"] == "accepted" or "cursor" in json.loads(t["anchor"]))
        if not on_draft or _relayed(acked, t):
            _send_thread(db, plan_id, owner, head, t, cur, replica)


def _send_actions(db: DB, plan_id: str, head: _Head, drafting: bool, acked: dict | None = None) -> None:
    """Send what the person did to threads the Library has: resolved,
    reopened, rejected, and on a live draft (``drafting``) accepted, once
    the relay has the accepted text (_relayed)."""
    rows = db.conn.execute(
        "SELECT t.id, t.kind, t.status, s.remote_id FROM plan_threads t JOIN plan_share_threads s"
        " ON s.plan_id=t.plan_id AND s.local_id=t.id"
        " WHERE t.plan_id=? AND t.parent_id IS NULL AND s.remote_id>0 AND t.status<>s.status", (plan_id,)).fetchall()
    for r in rows:
        action = THREAD_ACTIONS.get((r["kind"], r["status"]))
        body = {"action": action} if action else None
        if drafting and (r["kind"], r["status"]) == ("suggestion", "accepted"):
            body = DRAFT_ACCEPT if _relayed(acked, r) else None
        if body and head.send(f"/threads/{r['remote_id']}", dict(body)):
            with db.tx() as c:
                c.execute("UPDATE plan_share_threads SET status=? WHERE plan_id=? AND remote_id=?",
                          (r["status"], plan_id, r["remote_id"]))


def _send_votes(db: DB, plan_id: str, head: _Head) -> bool:
    """Send the person's picks the head doesn't have: a new head starts with no votes."""
    theirs = {d["id"]: d.get("confirmed") for d in head.view.get("decisions") or []}
    sent = False
    for decision, option in plan_docs.confirmed(db, plans._row(db, plan_id)).items():
        if decision in theirs and theirs[decision] != option:
            if head.send("/votes", {"decision": decision, "option": option}):
                sent = True
    return sent


def _send(db: DB, p: dict, view: dict, client, store, now: float, acked: dict | None = None,
          background: bool = False) -> tuple[bool, bool]:
    """Send what was done here: the text first, so what the person wrote on it
    can be placed (on a live draft, threads on its text wait for ``acked``,
    the threads as they stood when the relay last took the draft). Text the
    Library refuses for good doesn't stop the rest. One send at a time: while
    another holds the plan this one leaves it alone. Outside the background
    pass the text goes whatever the Library said of it before.
    Returns whether the Library took a new revision and whether it took any votes."""
    with db.tx() as c:
        held = c.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=? AND (claimed_at IS NULL OR claimed_at<?)",
                         (now, p["id"], now - CLAIM_FOR)).rowcount
        if held and not background:     # posted now; the mark stays until the Library takes a revision
            c.execute("UPDATE plan_shares SET text_next_attempt=NULL WHERE plan_id=?", (p["id"],))
    if not held:
        return False, False
    try:
        share_ = link(db, p["id"])
        head = _Head(db, p, share_["doc_id"], view, client, store, now=now, background=background)
        # With a live draft the text changes only there: the Library refuses revisions.
        drafting = bool(view.get("draft"))
        pushed = not drafting and _send_text(db, p["id"], head)
        from brindle import plan_as_built

        plan_as_built.reach_library(db, p, head, drafting)     # before the threads: it files one
        _send_threads(db, p["id"], share_["owner"], head, plan_docs.draft(db, p) if drafting else None, acked)
        _send_actions(db, p["id"], head, drafting, acked)
        from brindle import plan_answers

        plan_answers.push(db, p["id"], share_["owner"], head)        # before the picks, which may name them
        votes_sent = _send_votes(db, p["id"], head)
        if head.rev != view.get("rev"):        # a new head: votes on the old one no longer count
            local_rev = link(db, p["id"])["local_rev"]
            with db.tx() as c:
                _pull_votes(c, p["id"], share_["owner"], local_rev, head.view.get("decisions") or [], now,
                            head.view.get("rev"))
        if head.view is not view and not head.refused:      # an answer older than a refusal can't clear it
            _remember(db, p["id"], head.view)
        if head.text_refusal is not None and not background:     # Sync or Approve answers with it
            raise head.text_refusal
        return pushed, votes_sent
    finally:
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (p["id"],))


# -- the live draft -------------------------------------------------------------------------


class DraftLink(Protocol):
    """The relay connection a live draft's Loro updates travel on."""

    def pull(self, doc_id: str, since: bytes) -> tuple[bytes, bytes]:
        """The updates a replica at version ``since`` lacks, and the relay's version."""

    def push(self, doc_id: str, updates: bytes) -> None:
        """Hand the relay updates made here."""


# Each document's relay connection, by doc id, while the live client holds one.
# With none, sync trades nothing and the replica keeps what was typed here.
relays: dict[str, DraftLink] = {}


def _hunks(a: str, b: str) -> list[tuple[int, str, str]]:
    """Where ``b`` differs from ``a``, by whole words: ``(offset in a, a's text
    there, b's)``. An insertion takes the word after it (or before it, at the
    end) on both sides, so it has words to be found by."""
    ta, tb = _TOKENS.findall(a), _TOKENS.findall(b)
    at = [0]
    for t in ta:
        at.append(at[-1] + len(t))
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if i1 == i2 and i2 < len(ta):
            i2, j2 = i2 + 1, j2 + 1
        elif i1 == i2 and i1 > 0:
            i1, j1 = i1 - 1, j1 - 1
        out.append((at[i1], "".join(ta[i1:i2]), "".join(tb[j1:j2])))
    return out


def _mapped(a: str, b: str, start: int, length: int) -> int | None:
    """Where the span at ``start`` in ``a`` (on word boundaries) is in ``b``,
    by aligning the two word by word. It is placed only where ``b`` still has
    it with the words around it: inside one stretch both share, which also
    holds CONTEXT_WORDS words either side of it (or all ``a`` has, at its
    start or end). Never by its old offset, nor by a lone matching word: None
    if others changed it, or the words around it, since."""
    ta, tb = _TOKENS.findall(a), _TOKENS.findall(b)
    if not ta:                  # an empty text filled here: placed only while it is still empty
        return 0 if not tb else None
    at, bt = [0], [0]
    for t in ta:
        at.append(at[-1] + len(t))
    for t in tb:
        bt.append(bt[-1] + len(t))
    k1, k2 = bisect.bisect_left(at, start), bisect.bisect_left(at, start + length)
    left, words = k1, 0
    while left > 0 and words < CONTEXT_WORDS:
        left -= 1
        words += bool(_WORD.match(ta[left]))
    right, words = k2, 0
    while right < len(ta) and words < CONTEXT_WORDS:
        words += bool(_WORD.match(ta[right]))
        right += 1
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if op == "equal" and i1 <= left and right <= i2:
            return bt[j1] + start - at[i1]
    return None


def _carried(new: dict, ours: dict, base: dict) -> tuple[list[tuple[dict, str]], list[str]]:
    """What revision ``ours`` changed since ``base`` (the Library's revision
    it was made on), placed in ``new`` (the Library's head now, with its
    draft's text): suggestion anchors in ``new`` with their replacements,
    each placed by the words around it (_mapped). And the names of what it
    changed that can't be one: text changed there since, sections added,
    removed or retitled, decisions, the split, the ask."""
    was, mine = {s["id"]: s for s in base["sections"]}, {s["id"]: s for s in ours["sections"]}
    out, missed = [], []
    for sid in [plan_docs.LEDE, *was]:
        lede = sid == plan_docs.LEDE
        name = "the overview" if lede else was[sid]["title"]
        a = base["lede"] if lede else was[sid]["markdown"]
        b = ours["lede"] if lede else (mine[sid]["markdown"] if sid in mine else None)
        if b is None:
            missed.append(f"removed {name}")
            continue
        if not lede and any(was[sid].get(k) != mine[sid].get(k) for k in ("title", "kind", "caption")):
            missed.append(name)
        there = plan_docs._body(new, sid)
        for start, before, after in _hunks(a, b):
            pos = _mapped(a, there, start, len(before)) if there is not None else None
            if pos is None or len(before) > plan_docs.MAX_QUOTE:
                missed.append(name)
                continue
            anchor = {"kind": "text", "section": sid, "start": pos, "end": pos + len(before), "quote": before}
            if not before:
                anchor.update(plan_docs._context(there, pos))
            out.append((anchor, after))
    missed += [f"added {s['title']}" for sid, s in mine.items() if sid not in was]
    missed += [name for name in ("decisions", "split", "ask") if ours[name] != base[name]]
    return out, list(dict.fromkeys(missed))


def _carry_over(db: DB, p: dict, share_: dict, view: dict, replica: DraftReplica | None) -> int:
    """When the Library's draft reaches an open plan holding revisions the
    Library never took (made here before then, or by the supervisor since):
    the Library's head becomes the plan's revision, as a teammate's would,
    and what those revisions changed is filed as suggestions on the draft's
    text (``replica``), each with a cursor that follows its words, so nothing
    written here is lost, overwritten or left in conflict. What can't be
    placed there is named in a comment. Suggestions accepted in those
    revisions never reached the Library: they are open again. Claimed from
    the revision read here, in one transaction. Returns 1 if it ran."""
    if replica is None or p["state"] != "open" or share_["local_rev"] == p["rev"]:
        return 0
    from brindle import plan_as_built

    if plan_as_built.unsent_version(db.conn, p["id"], p["rev"]) is not None:
        return 0        # a version made here: it goes into the draft and is frozen there (reach_library)
    if not _written_past(db, p["id"], share_["local_rev"]):
        return 0        # a new draft nobody has written in yet (plans.start_draft): its version's own text
    ours = plan_docs.revision(db, p["id"])
    new = _readable(view, ours)
    authors = {r["author"] for r in db.conn.execute(
        f"SELECT author FROM plan_revisions WHERE plan_id=? AND rev>? AND {plan_docs.REVISION}",
        (p["id"], share_["local_rev"]))}
    by = plan_docs.SUPERVISOR if authors == {plan_docs.SUPERVISOR} else plan_docs.PERSON
    texts = replica.sections()
    onto = {**new, "lede": texts.get(plan_docs.LEDE, new["lede"]),
            "sections": [{**s, "markdown": texts.get(s["id"], s["markdown"])} for s in new["sections"]]}
    suggestions, missed = _carried(onto, ours, plan_docs.revision(db, p["id"], share_["local_rev"]))
    suggestions = [(plan_docs._with_cursor(replica, anchor), text) for anchor, text in suggestions]
    reopened = [t["id"] for t in _pending_accepts(db, p["id"], share_["local_rev"])]
    before = {s["id"]: s for s in ours["sections"]}
    after = {s["id"]: s for s in new["sections"]}
    changed = [sid for sid in dict.fromkeys([*before, *after]) if before.get(sid) != after.get(sid)]
    changed += [field for field in ("lede", "decisions", "split", "ask") if ours[field] != new[field]]
    author, at = _author(view.get("author")) or plan_docs.TEAMMATE + "unknown", time.time()
    with db.tx() as c:
        _require_share_head(c, p["id"], share_)
        rev = db.next_plan_rev(c, p["id"])
        claimed = c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, updated_at=?"
                            " WHERE id=? AND rev=? AND state='open'",
                            (rev, new["markdown"], json.dumps(new["decisions"]), json.dumps(new["split"]), new["ask"],
                             at, p["id"], p["rev"])).rowcount == 1
        if claimed:
            plan_docs.keep(c, ours)
            plan_docs.insert_revision(c, p["id"], rev, author, "edit", new["lede"], new["sections"], new["markdown"],
                                      new["decisions"], new["split"], new["ask"], changed, at)
            _set_head(c, p["id"], view["rev"], rev)
            for anchor, text in suggestions:
                plan_docs.file_thread(c, p["id"], rev, "suggestion", anchor, by, "", after=text)
            if missed:
                note = (f"r{ours['rev']} changed this here before the live draft reached this machine, and a draft "
                        f"holds only text, so these changes weren't carried into it: {', '.join(missed)}.")
                plan_docs.file_thread(c, p["id"], rev, "comment", {"kind": "section", "section": new["sections"][0]["id"]},
                                      by, note[:visuals.MAX_NOTE])
            if reopened:
                c.execute(f"UPDATE plan_threads SET status='open', updated_at=? WHERE id IN ({','.join('?' * len(reopened))})",
                          (at, *reopened))
    return int(claimed)


class _UnreadableSnapshot(RuntimeError):
    """The draft read failed before this attempt could send a change."""

    unsent = True


def _take_snapshot(db: DB, doc_id: str, got: dict, made: float | None = None) -> bool:
    """Bring this machine's replica up to the live draft the Library answered with (``got``, GET
    /design/draft's), making the first one from it: a draft's first state is the server's, so its
    text is never seeded twice. ``made``: the replica here when the draft was asked for
    (live_docs.refresh_draft). Returns whether the text here changed."""
    from brindle.pro import live_docs

    try:
        return live_docs.refresh_draft(db, doc_id, base64.b64decode(got["snapshot"], validate=True), made)
    except (KeyError, TypeError, binascii.Error, CrdtError) as e:
        raise _UnreadableSnapshot("the Library's live draft can't be read here") from e


def _draft(db: DB, p: dict, share_: dict, view: dict, client, store) -> tuple[DraftReplica | None, bool]:
    """This machine's replica of the document's live draft (None while the Library has none), and
    whether its text changed. While the draft is open it is read at every sync: no relay connection
    need be up, and what teammates typed is what the person and the supervisor read next. A frozen
    one's text comes in as a version."""
    doc_id, draft = share_["doc_id"], view.get("draft")
    if not draft:
        return None, False
    here = db.conn.execute("SELECT 1 FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone() is not None
    changed = False
    from brindle.pro import live_docs

    if not here or draft.get("frozen") is None:
        made = live_docs._made(db, doc_id)
        status, got = ad._call("GET", _path(doc_id, "/draft"), client=client, store=store)
        if status != 200:
            raise ad.Refused.from_response(
                status, got, message=f"the Library's live draft can't be read ({got.get('error') or status})")
        changed = _take_snapshot(db, doc_id, got, made)
        if changed:
            plan_docs._changed(db, p, p["rev"])
    return live_docs._replica(db, doc_id), changed and here     # None: discarded while it was read


def _trade(replica: DraftReplica, live: DraftLink) -> bool:
    """Take what teammates typed, then send the relay what it lacks from
    here; it then holds all of it. Returns whether the text here changed."""
    from brindle.pro import live_docs

    before = replica.sections()
    theirs, version = live.pull(replica.doc_id, replica.version())
    if theirs:
        with replica.db.tx() as c:
            live_docs._take_in(c, replica, theirs)
        replica.export_bootstrap()      # this holder reads what was just stored
    if replica.lacks(version):
        live.push(replica.doc_id, replica.export_updates(version))
    live_docs._acked(replica.db, replica.doc_id, replica.version(), replica.made)
    return replica.sections() != before


def sync(db: DB, plan_id: str, *, client=None, store=None, now: float | None = None,
         include_access: bool = False, background: bool = False) -> dict:
    """Take a teammate's new text if the plan hasn't changed here, bring back
    what teammates wrote, then send what was done here; with a live draft,
    trade its updates on the document's relay (``relays``) last. Pulled first, so a refused send still
    leaves their comments here. Returns the link, plus ``pulled`` (how many
    things changed here) and ``pushed``. Refused for want of a Team plan the
    server confirms has ended, it syncs nothing and the plan becomes a
    personal doc; any other failure is raised. ``background``: the daemon's
    pass (sync_open), which posts text the Library refused for good only on
    its schedule; any other sync posts it again."""
    with plan_docs.revision_guard(db, plan_id):
        return _sync(db, plan_id, client=client, store=store, now=now, include_access=include_access,
                     background=background)


def _sync(db: DB, plan_id: str, *, client, store, now: float | None, include_access: bool,
          background: bool = False) -> dict:
    p = plan_docs._plan(db, plan_id)
    client, store = ad._session(client, store)
    access, names = None, None
    try:
        share_ = _shared(db, p["id"], store)
        doc_id = share_["doc_id"]
        names_share = share_
        if include_access:
            from brindle.pro import share_access

            meta, view, names = share_access.plan_reads(db, p, doc_id, client, store, metadata_optional=True)
            if meta is not None:
                access = {"shared": True, **share_access.plan_summary(db, p, meta, view, names)}
        else:
            view = review_policies.ask(db, p, "GET", _path(doc_id), document=True, design=True, client=client,
                                       store=store)
    except RuntimeError as e:
        no_team = not isinstance(e, ad.Refused) or e.code == NO_FEATURE     # an outage or org rule says nothing of it
        if no_team and _note_ended(db, p, _issued(client, store)):
            return {**link(db, p["id"]), "pulled": 0, "pushed": False}
        raise
    _team_active(db, p, store)
    pending_threads = {row["id"] for row in _unsent(db, p["id"])}
    previous_rev = share_["local_rev"]
    share_ = _import(db, p, share_, view)
    imported = share_["local_rev"] - previous_rev
    _require_share_head(db.conn, p["id"], share_)
    # The draft's updates go before the threads, so what those are anchored on is there.
    # Threads as they stand before the draft is read: only what the relay then took can go with them.
    held = {r["id"]: r["status"] for r in db.conn.execute(
        "SELECT id, status FROM plan_threads WHERE plan_id=?", (p["id"],))}
    replica, typed = _draft(db, p, share_, view, client, store)
    live, acked = relays.get(share_["doc_id"]), None
    if replica is not None:
        from brindle.pro import live_docs

        if live is not None:
            typed, acked = _trade(replica, live) or typed, held
        elif not live_docs.unsent(db, doc_id):      # no link here, and the Library holds all of this text
            acked = held
    if not imported:
        imported = _carry_over(db, p, share_, view, replica)
        if imported:
            share_ = {**share_, "local_rev": p["rev"] + imported, "remote_rev": view["rev"]}
    if imported:
        p = plan_docs._plan(db, p["id"])
        if p["rev"] != share_["local_rev"]:
            raise ServiceError("stale", "The plan changed during sync.", 409)
    changes = _pull(db, p, share_, view, doc_id=doc_id, owner=names_share["owner"])
    from brindle import plan_ownership

    # Who owns it now, whatever the send below does (never raises).
    plan_ownership.apply_view(db, p["id"], view, client=client, store=store)
    if not include_access and share_["doc_id"] == doc_id and (changes or imported or share_["names_pending"]):
        names_share = share_
        names = member_names(doc_id, client=client, store=store)
    names_changed = _remember_names(db, names_share, names) if names is not None else None
    if names_changed is None and (changes or imported):
        # Another sync may have cleared the earlier token before we pulled these changes.
        db.conn.execute("UPDATE plan_shares SET names_pending=? WHERE plan_id=? AND doc_id=?",
                        (uuid4().hex, p["id"], doc_id))
    changes += bool(names_changed)
    if changes:
        plan_docs._changed(db, p, p["rev"])
    try:
        pushed, votes_sent = _send(db, p, view, client, store, time.time() if now is None else now, acked,
                                   background)
    finally:
        # The owner's steps once the answers and votes went (an approval's sign-off and claim). Never raises.
        plan_ownership.at_sync(db, p["id"], view, client=client, store=store)
    delivery_changed = pending_threads and pending_threads.difference(row["id"] for row in _unsent(db, p["id"]))
    if pushed or votes_sent or imported or typed or delivery_changed:
        plan_docs._changed(db, p, p["rev"])
    author = view.get("author")
    asked_by = (plan_docs.TEAMMATE + author if isinstance(author, str) and author and author != names_share["owner"]
                else plan_docs.PERSON)
    if plans.record_library_freeze(db, p["id"], asked_by) == "asked":
        # the quiet is over: the reviewers named on the draft are asked now
        try_send_wanted_reviewers(db, p["id"], client=client, store=store)
    plans.settle_held_approval(db, p["id"], signoffs_only=True)
    return {**link(db, p["id"]), "pulled": imported + typed + changes, "pushed": pushed,
            **({"access": access} if access is not None else {})}


def sign_off(db: DB, plan_id: str, rev: Any, *, version: Any = None, client=None, store=None) -> dict:
    """The person's own sign-off on the revision on screen (``rev``), for when
    they are one of its reviewers. The revision is sent first if the Library
    doesn't have it, so what they read is what they sign. On a live doc,
    ``version`` is the frozen version on screen: the sync may bring it in as a
    new revision, which is then the one signed. Returns the link."""
    p = plan_docs._plan(db, plan_id)
    _review_open(db, p)
    version = plans._version(version)
    if plans.came_in_as(db, p, version):
        rev = p["rev"]          # an earlier sync brought the version on screen in: it is this revision
    plan_docs._on_screen(p, rev)
    if version is None:
        doc_templates.require(db, p["id"], doc_templates.SIGN_OFF, plan_docs.current(db, p)["sections"])
    client, store = ad._session(client, store)
    sync(db, p["id"], client=client, store=store)
    p = plans.caught_up(db, p, rev, version)
    # The Library revision signed is read once, here: a sync landing later can't change what is sent,
    # and the Library refuses it (stale) if its head has moved on since.
    share_ = link(db, p["id"])
    if version is not None and (share_ is None or share_["remote_rev"] != version):
        raise ServiceError("stale", f"version {version} isn't the one out for sign-off now; read the plan again",
                           409, rev=p["rev"])
    if share_["local_rev"] != p["rev"]:
        raise RuntimeError(f"r{p['rev']} isn't the Library's current revision, so it can't be signed off")
    if version is not None:     # the frozen version is signed as its own text: the revision it came in as here
        doc_templates.require(db, p["id"], doc_templates.SIGN_OFF,
                              plan_docs.revision(db, p["id"], share_["local_rev"])["sections"])
    try:
        answer = review_policies.ask(db, p, "POST", _path(share_["doc_id"], "/sign-offs"),
                                     {"rev": share_["remote_rev"]}, document=False, client=client, store=store)
    except ad.Refused as e:
        stale_if_not_a_version(e, lambda: _rev_after_sync(db, p, client, store))
        raise
    if _remember(db, p["id"], answer):
        plan_docs._changed(db, p, p["rev"])
    plans.settle_held_approval(db, p["id"], signoffs_only=True)
    return link(db, p["id"])


def stale_if_not_a_version(e: ad.Refused, rev_now: Callable[[], Any]) -> None:
    """If the Library refused a sign-off as ``not_a_version`` (what was signed isn't its latest
    version, so a newer one is out for sign-off), refuse as stale, naming the revision to read
    now (``rev_now()``). Any other refusal returns, for the caller to raise."""
    if e.status == 409 and e.code == NOT_A_VERSION:
        raise ServiceError("stale", "A newer version of this plan is out for sign-off; read it again.", 409,
                           rev=rev_now())


def _rev_after_sync(db: DB, p: dict, client, store) -> int:
    """Bring in the newer version a ``not_a_version`` refusal names (a sync that fails leaves that
    to the next one: the refusal says nothing more), and give the plan's revision to read now."""
    try:
        sync(db, p["id"], client=client, store=store)
    except Exception:  # noqa: BLE001 - unknown: the stale answer still stands, and a later sync brings it in
        log.info("brindle: couldn't sync plan %s after the Library named a newer version", p["id"], exc_info=True)
    return plan_docs._plan(db, p["id"])["rev"]


# -- when the Library can't confirm a review ------------------------------------------------


def _unreachable(e: Exception) -> bool:
    from brindle.pro import auth

    return isinstance(e, auth.TransportError) or (isinstance(e, auth.AuthError) and e.code in ("network", "lock_timeout"))


def _no_entitlement_why(store) -> str:
    """No verified entitlement here: renewing it says whether that is the network or the sign-in."""
    from brindle.pro import auth, credentials

    warm = auth.warm_for(store or credentials.default_store())
    if warm is not None:
        # The daemon's warm sign-in renews it in the background, never on this request.
        e = warm.recover()
        if e is None:
            return plans.LIBRARY_ERROR
        return plans.OFFLINE if _unreachable(e) else plans.SIGN_IN
    client, store = ad._session(None, store)
    try:
        auth.refresh(client, store)
    except Exception as e:  # noqa: BLE001 - anything but the network means they have to sign in again
        return plans.OFFLINE if _unreachable(e) else plans.SIGN_IN
    return plans.LIBRARY_ERROR


def why_unconfirmed(db: DB, plan_id: str, e: Exception, store=None) -> str:
    """What stopped the Library confirming this plan's review, as a key of
    plans.UNCONFIRMED: the failure's own words never reach the person."""
    from brindle import airgap
    from brindle.pro import auth, license

    if isinstance(e, ad.Refused):
        return plans.KEY_UNAVAILABLE if e.code == "key_unavailable" else plans.LIBRARY_ERROR
    if _unreachable(e) or airgap.enabled():
        return plans.OFFLINE
    if isinstance(e, auth.AuthError):
        signed_out = e.revoked or e.code in ("invalid_grant", "invalid_token", "not_logged_in")
        return plans.SIGN_IN if signed_out else plans.LIBRARY_ERROR
    try:
        ent = license.current(refresh=False, store=store)
    except Exception:  # noqa: BLE001 - no entitlement to read
        return _no_entitlement_why(store)
    share_ = link(db, plan_id)
    return (share_ is not None and _not_its_sharer(share_, ent)) or (plans.OFFLINE if ent.in_grace else plans.LIBRARY_ERROR)


def _not_its_sharer(share_: dict, ent) -> str | None:
    """Why the account signed in (``ent``) can't act on this share, as _own
    refuses it: another account, or this one in another org; None if it can."""
    if ent.sub != share_["owner"]:
        return plans.OTHER_ACCOUNT
    if share_["org_id"] not in (None, ent.org_id):
        return plans.OTHER_ORG
    return None


def _note_unconfirmed(db: DB, plan_id: str, e: Exception, store, ent=None) -> None:
    """A background pass failed on a plan: keep the reason on screen current
    for one someone tried to approve. One the signed-in account (``ent``)
    can't act on at all is noted whoever waits: until it is, every sync,
    access read and reviewer change refuses it before asking the Library, and
    its review would only read as it last stood."""
    share_ = link(db, plan_id)
    mismatch = _not_its_sharer(share_, ent) if share_ is not None and ent is not None else None
    if mismatch is None and db.conn.execute(
            "SELECT 1 FROM plan_shares WHERE plan_id=? AND (unconfirmed IS NOT NULL OR approve_wanted"
            " IS NOT NULL)", (plan_id,)).fetchone() is None:
        return                  # nobody is waiting on it: not worth asking the sign-in why
    why = mismatch or why_unconfirmed(db, plan_id, e, store)
    with db.tx() as c:
        changed = c.execute("UPDATE plan_shares SET unconfirmed=? WHERE plan_id=? AND unconfirmed IS NOT ?",
                            (why, plan_id, why)).rowcount
    if changed:
        p = plans.get(db, plan_id)
        plan_docs._changed(db, p, p["rev"])


def account(store=None) -> str | None:
    """Who is signed in here, by the verified entitlement held; None if that can't be said."""
    ent = signed_in(store)
    return ent.sub if ent is not None else None


def signed_in(store=None):
    """The verified entitlement held here (its account and org); None if there is none to read."""
    from brindle.pro import auth, credentials, license

    try:
        if store is None and (current := credentials.request_store()) is not None:
            store = auth.warm_view(current)
        return license.current(refresh=False, store=store)
    except Exception:  # noqa: BLE001 - nobody can be named
        return None


def may_stop(row, who: str | None) -> bool:
    """Whether ``who`` may stop sharing a plan the Library can't confirm: the
    account that shared it, and only if no review state seen here ever had
    required reviewers or org rules, and the last answer was neither a
    refusal (of access or by a rule) nor unreadable. No answer yet can't show
    there are no rules."""
    review = json.loads(row["review"])
    if row["access_refused"] == NOT_FOUND:
        # Reading its design found no document (review_policies.refused keeps this for nothing
        # else), so no review is left to bypass.
        return who == row["owner"]
    unconfirmed = row["unconfirmed"] is not None or row["text_refused"] is not None   # its text refused too
    return (unconfirmed and who == row["owner"] and not row["review_asked"]
            and row["access_refused"] is None and not review.get(review_policies.REFUSED)
            and not plans.demands_review(review))


def _delivered_number(c, row) -> int:
    """The highest approval number a freeze delivered for this plan: one the Library lists (the share's
    kept ``versions``) that is not withdrawn, at the revision this plan stamped with it (``library_rev``),
    whatever number the version has here. 0 when none."""
    listed = json.loads(row["review"] or "{}").get("versions")
    made = {r["library_rev"] for r in c.execute(
        "SELECT library_rev FROM plan_versions WHERE plan_id=? AND library_rev IS NOT NULL", (row["plan_id"],))}
    return max((v["version"] for v in numbered_versions(listed)
                if v.get("state") != WITHDRAWN and v["rev"] in made), default=0)


def drop_share(c, row) -> None:
    """Take a plan's share out in ``c``'s transaction (the caller's): its Library doc
    is queued to be unshared (:func:`_send_unshares`, at the next pass that reaches
    the Library), and its threads and link go. Whatever the review state."""
    if row["doc_id"] is not None:
        c.execute("INSERT OR REPLACE INTO plan_unshares (doc_id, owner, created_at) VALUES (?,?,?)",
                  (row["doc_id"], row["owner"], time.time()))
        # The save row follows the head the share left (its synced revision), so a later save never takes an
        # older save's text for the head. Every approval number the share delivered is kept as accepted, never
        # sent again; a head with no approval keeps the number its row held.
        c.execute("UPDATE plan_library_saves SET local_rev=(SELECT local_rev FROM plan_shares WHERE plan_id=?1),"
                  " remote_rev=(SELECT remote_rev FROM plan_shares WHERE plan_id=?1),"
                  " local_version=COALESCE((SELECT MAX(v.version) FROM plan_versions v WHERE v.plan_id=?1 AND v.rev="
                  " (SELECT local_rev FROM plan_shares WHERE plan_id=?1)"
                  # Only one the Library was given: a number asked for on text it already had is still owed.
                  " AND (v.library_rev IS NOT NULL OR EXISTS (SELECT 1 FROM plan_share_revs m JOIN plan_shares s"
                  " ON s.plan_id=m.plan_id AND s.doc_id=m.doc_id WHERE m.plan_id=v.plan_id AND m.local_rev=v.rev"
                  " AND m.version=v.version))), local_version),"
                  " accepted_version=NULLIF(MAX(COALESCE(accepted_version, 0), ?2), 0)"
                  " WHERE plan_id=?1", (row["plan_id"], _delivered_number(c, row)))
    c.execute("DELETE FROM plan_share_threads WHERE plan_id=?", (row["plan_id"],))
    c.execute("DELETE FROM plan_shares WHERE plan_id=?", (row["plan_id"],))


def stop_sharing(db: DB, plan_id: str, rev: Any, *, store=None) -> None:
    """Make a plan the Library can't confirm a personal doc, so it can be
    approved as one. The check and the change are one transaction, so a sync
    landing a reviewer can't slip in between. Teammates lose the document at
    the next pass that reaches the Library (:func:`_send_unshares`)."""
    p = plan_docs._plan(db, plan_id)
    plan_docs._on_screen(p, rev)
    who = account(store)
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        row = c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        allowed = p["state"] == "open" and row is not None and row["doc_id"] is not None and may_stop(row, who)
        if allowed:
            drop_share(c, row)
    if not allowed:
        raise ServiceError("stop_sharing_refused", "This plan's sharing can't be stopped from here: its review has "
                           "to be confirmed by the Library.", 409)
    plan_docs._changed(db, p, p["rev"])


def open_shares_of(db: DB, doc_ids: list[str]) -> list[dict]:
    """The open plans shared for review through any of these Library
    documents, as ``{plan_id, title}``: what deleting the document would strand."""
    ids = [d for d in doc_ids if d]
    if not ids:
        return []
    rows = db.conn.execute(
        f"SELECT p.id, p.markdown FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
        f" WHERE p.state='open' AND s.doc_id IN ({','.join('?' * len(ids))})", ids).fetchall()
    return [{"plan_id": r["id"], "title": plans._title(r["markdown"]) or r["id"]} for r in rows]


def release_deleted(db: DB, doc_ids: list[str]) -> list[str]:
    """Unshare, here, the open plans whose Library document was deleted, as
    :func:`stop_sharing` does, so each becomes a personal doc again instead of
    syncing against a document that is gone. Nothing is left to unshare on the
    Library. Returns the plans released."""
    ids = [d for d in doc_ids if d]
    released = []
    for share_ in open_shares_of(db, ids):
        with db.tx() as c:
            gone = c.execute(f"DELETE FROM plan_shares WHERE plan_id=? AND doc_id IN ({','.join('?' * len(ids))})"
                             " RETURNING plan_id, doc_id, owner, local_rev", (share_["plan_id"], *ids)).fetchone()
            if gone:
                c.execute("DELETE FROM plan_share_threads WHERE plan_id=?", (gone["plan_id"],))
                # Revisions of the document that is gone: a replacement counts its own from 1.
                c.execute("UPDATE plan_versions SET library_rev=NULL WHERE plan_id=?", (gone["plan_id"],))
                # A saved revision without a document prevents automatic recreation. Older direct
                # shares have no save record, so keep that revision from the share itself.
                if c.execute("UPDATE plans SET library_doc_id=NULL WHERE id=?"
                             " AND (library_doc_id=? OR library_doc_id IS NULL)",
                             (gone["plan_id"], gone["doc_id"])).rowcount:
                    c.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev) VALUES (?,?,?)"
                              " ON CONFLICT(plan_id) DO UPDATE SET local_rev=COALESCE(local_rev, excluded.local_rev)",
                              (gone["plan_id"], gone["owner"], gone["local_rev"]))
        if gone:
            p = plans.get(db, share_["plan_id"])
            plan_docs._changed(db, p, p["rev"])
            released.append(p["id"])
    return released


def _gone(e: Exception) -> bool:
    return isinstance(e, ad.Refused) and e.status == 404


def _unshare(doc_id: str, client, store) -> None:
    """Take a document out of every scope but its owner's. Already gone counts as done."""
    from urllib.parse import quote

    try:
        doc = ad.api("GET", ad._doc_path(doc_id), client=client, store=store)
    except ad.Refused as e:
        if _gone(e):
            return
        raise
    owner = doc.get("scope")
    if not isinstance(owner, dict):
        raise RuntimeError("the Library didn't say who owns this plan")
    for scope in doc.get("scopes") or []:
        if scope == owner:
            continue
        path = ad._doc_path(doc_id, f"/share/{quote(scope['kind'], safe='')}/{quote(scope['id'], safe='')}")
        try:
            ad.api("DELETE", path, client=client, store=store)
        except ad.Refused as e:
            if not _gone(e):
                raise


def _send_unshares(db: DB, owner: str, client, store) -> None:
    """Unshare what this account stopped sharing. One failure leaves that one for the next pass."""
    for row in db.conn.execute("SELECT doc_id FROM plan_unshares WHERE owner=?", (owner,)).fetchall():
        try:
            _unshare(row["doc_id"], client, store)
        except Exception:  # noqa: BLE001 - offline, the org's key revoked: the next pass tries again
            log.debug("brindle: couldn't unshare %s yet", row["doc_id"], exc_info=True)
            continue
        with db.tx() as c:
            c.execute("DELETE FROM plan_unshares WHERE doc_id=?", (row["doc_id"],))


def _note_lapses(db: DB, client, store) -> None:
    """Without Team, get the server's word if any of this account's plans in
    review needs it: one it hasn't confirmed ended, or confirmed a while ago.
    A pass with none of those doesn't ask."""
    from brindle.pro import license

    try:
        stored = license.current(refresh=False, store=store)
    except Exception:  # noqa: BLE001 - logged out: no account whose plan could be said to have ended
        return
    due = db.conn.execute("SELECT s.plan_id FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                          " WHERE s.doc_id IS NOT NULL AND (s.lapsed_at IS NULL OR s.lapsed_at<?) AND s.owner=?"
                          " AND s.org_id=? AND p.state IN ('open','redirected')",
                          (time.time() - LAPSE_CHECK_AFTER, stored.sub, stored.org_id)).fetchone()
    if due is not None:
        _note_ended(db, plans.get(db, due["plan_id"]), _issued(client, store))


def sync_open(db: DB, *, client=None, store=None, now: float | None = None) -> int:
    """Sync every shared plan still in review, for the daemon's background
    pass (a building plan's review is closed). One plan's failure doesn't
    stop the rest. First every save a plan still owes is made (save_owed): a plan proposed,
    revised or asked since the last pass is saved privately to its one Library document by
    this pass, never on the caller's way. Library members can send their review changes. With Team, a plan whose Team
    plan had ended picks its document back up. An approval held for the
    Library is settled once it has answered. Returns how many synced."""
    from brindle.pro import doc_questions, shared_reader

    client, store = ad._session(client, store)
    unavailable = None
    try:
        ent = ad.require_entitlement(store)
    except Exception as e:  # noqa: BLE001 - logged out or air-gapped
        unavailable = e
    else:
        shared_reader.drain_pending(db, ent.sub, client, store, org_id=ent.org_id)
        # Every plan is saved to the Library, private until shared: a Library without Team keeps them too.
        save_owed(db, client=client, store=store, now=now)
        if TEAM_FEATURE not in ent.features:
            unavailable = ad.NotEntitled("Sharing a plan requires a Team plan.")
    if unavailable is not None:
        _note_lapses(db, client, store)
        for row in db.conn.execute("SELECT plan_id FROM plan_shares WHERE unconfirmed IS NOT NULL"
                                   " OR approve_wanted IS NOT NULL").fetchall():
            _note_unconfirmed(db, row["plan_id"], unavailable, store)
        return 0
    doc_questions.sweep(db, ent.sub, client, store)
    _send_unshares(db, ent.sub, client, store)
    from brindle import plan_ownership

    # A release cut short by brindle's end, finished first: the syncs and progress below send what it left.
    plan_ownership.recover_releases(db, now=now, client=client, store=store)     # never raises
    done = 0
    # An approved plan's comments keep coming back while this account owns or builds it (finding F3,
    # docs/design/plan-ownership/spec.md): the ownership block a sync stored with the share says so.
    # A copy closed with its session can still owe the Library its owner's first sync.
    for row in db.conn.execute("SELECT s.plan_id FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                               " LEFT JOIN agents a ON a.id=p.root_id"
                               " WHERE s.doc_id IS NOT NULL AND ((a.id IS NOT NULL AND (p.state IN ('open','redirected')"
                               " OR (p.state='approved' AND (:me IN (json_extract(s.review, '$.owner.id'),"
                               " json_extract(s.review, '$.build.by.id'))"
                               # or it builds parts of someone else's plan
                               " OR EXISTS (SELECT 1 FROM json_each(s.review, '$.parts.items') i"
                               " WHERE json_extract(i.value, '$.holder.id')=:me)))))"
                               # A version updated to match the code that the Library doesn't have yet.
                               " OR (p.state<>'taken' AND EXISTS (SELECT 1 FROM plan_versions v WHERE v.plan_id=p.id"
                               " AND v.rev=p.rev AND v.as_built_commit IS NOT NULL AND v.library_rev IS NULL))"
                               " OR (a.id IS NULL AND p.state<>'taken' AND s.owner=:me"
                               " AND json_extract(s.review, '$.owner.id')=s.owner"
                               " AND json_extract(s.review, '$.awaiting_owner_sync')=1))",
                               {"me": ent.sub}).fetchall():
        try_send_wanted_reviewers(db, row["plan_id"], client=client, store=store)    # still owed: the next pass asks again
        try:
            sync(db, row["plan_id"], client=client, store=store, now=now, background=True)
            done += 1
        except Exception as e:  # noqa: BLE001 - offline, another account's plan: the next pass tries again
            if isinstance(e, ServiceError) and e.code == "restore_in_progress":
                continue
            log.debug("brindle: couldn't sync shared plan %s", row["plan_id"], exc_info=True)
            _note_unconfirmed(db, row["plan_id"], e, store, ent)
            continue
        try:
            plans.settle_held_approval(db, row["plan_id"])
        except Exception:  # noqa: BLE001 - it stays held: the next pass looks again
            log.warning("brindle: couldn't settle plan %s's held approval", row["plan_id"], exc_info=True)
    plan_progress.sweep(db, ent.sub, getattr(ent, "org_id", None), client=client, store=store)   # never raises
    plan_ownership.refresh_taken(db, client=client, store=store)    # a copy handed back comes back (never raises)
    plan_ownership.resume_imports(db, client=client, store=store)   # a Build from the board that stopped
    return done
