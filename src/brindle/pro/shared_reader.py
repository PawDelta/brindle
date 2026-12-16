"""A teammate's reader for a design someone else shared (brindle Pro, Team plan
and up): the other half of :mod:`brindle.pro.shared_docs`. The contract is
docs/shared-designs-api.md in pawdelta-web.

Everything here is keyed by the Library's document id. A teammate has no plan
on this machine, so nothing is written to it: no plan row, no copy on disk. A
read asks the Library each time and the app holds the answer in memory, so
losing access means losing the doc. Review changes stay in the signed-in
account's outbox until the Library takes or refuses them. The reader gets
delivery receipts for the revision and item it changed.

A teammate reads, comments, suggests, votes and signs off. Editors can
restore a retained revision. The reader only resolves or reopens a thread.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from typing import Any, Callable
from urllib.parse import quote, urlencode

from brindle import plan_docs, plans
from brindle.db import DB
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs as sd
from brindle.redact import mask
from brindle.service.dto import SharedDesignDTO, SharePeopleDTO
from brindle.service.errors import ServiceError

THREAD_ACTIONS = ("resolve", "reopen")
ANCHOR_FIELDS = ("kind", "section", "start", "end", "quote", "decision", "option", "state",
                 "node", "point", "src", "removed", "changed")
ANCHOR_KINDS = ("text", "diagram", "decision", "section")
REVISION_SOURCES = ("proposal", "edit", "suggestion")
UNTITLED = "Plan"
ON_PLAN_ROLES = ("author", "required", "optional", "editor", "suggester", "commenter")   # SharePersonDTO's


def _who(sub: Any, me: str) -> str:
    return plan_docs.PERSON if sub == me else str(sub)


def _at(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _anchor(raw: Any) -> dict | None:
    if not isinstance(raw, dict) or raw.get("kind") not in ANCHOR_KINDS:
        return None
    out = {k: raw[k] for k in ANCHOR_FIELDS if raw.get(k) is not None}
    if "quote" in out:
        out["quote"] = mask(out["quote"])
    return out


def _reply(r: Any, me: str) -> dict | None:
    if not isinstance(r, dict) or not isinstance(r.get("id"), int) or not isinstance(r.get("author"), str):
        return None
    return {"id": r["id"], "author": _who(r["author"], me), "text": mask(r.get("text") or ""), "at": _at(r.get("at")),
            "from_supervisor": r.get("from_supervisor") is True}


def _thread(t: Any, me: str) -> dict | None:
    """A Library thread as the doc shows it, or None for a row this brindle can't read."""
    if (not isinstance(t, dict) or not isinstance(t.get("id"), int) or t.get("kind") not in ("comment", "suggestion")
            or t.get("status") not in sd.STATUSES or not isinstance(t.get("author"), str)):
        return None
    anchor = _anchor(t.get("anchor"))
    if anchor is None:
        return None
    out = {"id": t["id"], "kind": t["kind"], "rev": t["rev"] if isinstance(t.get("rev"), int) else 0,
           "author": _who(t["author"], me), "text": mask(t.get("text") or ""), "anchor": anchor,
           "status": t["status"], "at": _at(t.get("at")), "question": t.get("question") is True,
           "replies": [r for r in (_reply(x, me) for x in t.get("replies") or []) if r]}
    if t["kind"] == "suggestion":
        out.update(before=anchor.get("quote", ""), after=mask(t.get("after") or ""))
    by, name, at = sd.resolution(t)
    if by is not None or name is not None or at is not None:
        out.update(resolved_by=_who(by, me) if by is not None else None, resolved_by_name=name, resolved_at=at)
    return out


def _gate(view: dict, me: str) -> dict:
    """The review's standing as this account sees it, counted as the author's gate is."""
    read = plans._review_rows(view)
    people, rules = read or ({}, [])
    asked: dict[str, float] = {}
    for t in view.get("threads") or []:
        if isinstance(t, dict) and t.get("status") == "open" and not t.get("question") and isinstance(t.get("author"), str):
            asked[t["author"]] = max(asked.get(t["author"], 0.0), _at(t.get("at")))
    signed = plans._signed(view)
    rows, policies, required, met, unmet, changes = plans.tally(people, rules, signed, asked, read is not None, me)
    if read is None:
        state, reason = "waiting", "brindle can't read this plan's review state."
    elif changes:
        state, reason = plans.CHANGES, f"Changes requested by {', '.join(changes)}."
    elif unmet:
        state, reason = "waiting", f"Waiting on {', '.join(unmet)} ({met} of {len(required)} required sign-offs)."
    else:
        state, reason = "ready", None
    return {"state": state, "reason": reason, "required": len(required), "signed": met, "waiting_on": unmet,
            "reviewers": rows, "policies": policies, "live": bool(view.get("draft")),
            "change_request_threads": sd.active_change_requests(view, signed),
            "live_restore": isinstance(view.get("draft"), dict) and not view["draft"].get("frozen")
            and plan_docs.live_restore(view)}


def _can(view: dict, me: str, name: str) -> bool:
    """What the Library says this account may do: its own flags, else its row of the grants."""
    if isinstance(view.get(name), bool):
        return view[name]
    grants = view.get("permissions")
    own = grants.get(me) if isinstance(grants, dict) else None
    return isinstance(own, dict) and bool(own.get(name) or own.get("can_edit"))


def _can_sign(view: dict, me: str, author: Any) -> bool:
    """Use the Library's decision, or infer eligibility on older servers."""
    if "can_sign_off" in view:
        return view["can_sign_off"] is True
    people = view.get("reviewers") or []
    return me == author or bool(view.get("policy_reviewers")) or any(isinstance(r, dict) and r.get("sub") == me for r in people)


def _answers(view: dict, decision: str, cast: dict[str, list[str]], me: str) -> list[dict]:
    """A decision's own answers (brindle.plan_answers), each locked once someone else picked it."""
    from brindle import plan_answers

    return [{"id": a["id"], "text": mask(a["text"])[:plan_answers.MAX_TEXT], "author": _who(a["author"], me),
             "at": _at(a.get("at")), "locked": any(s != a["author"] for s in cast.get(a["id"], []))}
            for d, a in plan_answers._theirs(view.get("decisions")) if d == decision]


def _dto(doc_id: str, view: dict, me: str, *, review: bool = True, names: dict | None = None) -> dict:
    if not isinstance(view.get("rev"), int):
        raise RuntimeError("the Library's answer has no revision")
    content = sd._readable(view)                 # checked and masked as a supervisor's proposal is: it is drawn here
    votes = {d.get("id"): d.get("votes") or {} for d in view.get("decisions") or [] if isinstance(d, dict)}
    decisions = []
    for d in content["decisions"]:
        cast = {option: [str(s) for s in subs] for option, subs in votes.get(d["id"], {}).items() if isinstance(subs, list)}
        decisions.append({**d, "votes": {option: [_who(s, me) for s in subs] for option, subs in cast.items()},
                          "confirmed": next((option for option, subs in cast.items() if me in subs), None),
                          "answers": _answers(view, d["id"], cast, me)})
    history = [r for r in view.get("revisions") or [] if isinstance(r, dict) and isinstance(r.get("rev"), int)
               and r.get("source") in REVISION_SOURCES]
    author = history[0].get("author") if history else view.get("author")
    threads = [t for t in (_thread(x, me) for x in view.get("threads") or []) if t]
    for thread in threads:
        anchor = thread["anchor"]
        if anchor["kind"] == "diagram":
            anchor.pop("removed", None)
            anchor.pop("changed", None)
            figure = plan_docs._section(content, anchor.get("section"))
            if figure and figure["kind"] in plan_docs.DIAGRAMS:
                anchor.update(plan_docs._pin_where(sd._anchor(anchor, None) or {}, figure["markdown"], figure["kind"]))
        for row in [thread, *thread["replies"]]:
            row["author_name"] = (names or {}).get(row["author"], "A teammate") if row["author"] != plan_docs.PERSON else None
    sign_off = view.get("sign_off") if review else None
    raw_sign_offs = view.get("sign_offs") if review else None
    sign_offs = [{"sub": s["sub"], "rev": s["rev"], "at": _at(s.get("at")), "optional": s.get("optional")}
                 for s in (raw_sign_offs or []) if isinstance(s, dict)
                 and isinstance(s.get("sub"), str) and isinstance(s.get("rev"), int)]
    reference = view.get("reference")
    return SharedDesignDTO(
        id=doc_id, session="", title=view.get("title") or UNTITLED, rev=view["rev"], state="open", ask=content["ask"],
        markdown=content["markdown"], lede=content["lede"], sections=content["sections"], decisions=decisions,
        split=[], queued=0, created_at=_at(history[0].get("at")) if history else 0.0,
        reference=mask(reference) if isinstance(reference, str) else None,
        revisions=[{"rev": r["rev"], "author": _who(r.get("author"), me), "source": r["source"],
                    "title": mask(r["title"]) if isinstance(r.get("title"), str) else None,
                    "changed": r.get("changed") or [], "at": _at(r.get("at"))} for r in history],
        threads=threads, teammate_names=names or {},
        gate=_gate(view, me) if review else None, me=me,
        author=_who(author, me) if isinstance(author, str) else None,
        can_edit=_can(view, me, "can_edit"),     # may write in its live draft (the reader's Editing)
        can_comment=_can(view, me, "can_comment"), can_suggest=_can(view, me, "can_suggest"),
        can_sign_off=review and _can_sign(view, me, author),
        sign_off=sign_off if sign_off in ("required", "optional") else None,
        sign_offs=sign_offs,
        access_request=view.get("access_request"),
        signed_off=any(s["sub"] == me and s["rev"] == view["rev"] for s in sign_offs)).to_json()


def _title(doc_id: str, client, store) -> str | None:
    """Read the title from the doc's own entry, when available."""
    from brindle.pro import auth

    try:
        meta = ad.api("GET", ad._doc_path(doc_id), client=client, store=store)
    except (RuntimeError, auth.AuthError, auth.TransportError):
        return None
    title = meta.get("title")
    return mask(title) if isinstance(title, str) and title.strip() else None


def _titled(doc_id: str, view: dict, client, store) -> dict:
    if isinstance(view.get("title"), str) and view["title"].strip():
        return view
    title = _title(doc_id, client, store)
    return {**view, "title": title} if title else view


def _deliver(db, me, doc_id, client, store, **options):
    from brindle import plan_outbox

    def call(path, payload):
        return _call_design(doc_id, "POST", path, payload, client, store)

    def load():
        return ad.api("GET", sd._path(doc_id), client=client, store=store)

    return plan_outbox.deliver(db, me, doc_id, call, load, **options)


def acknowledge_receipts(db, doc_id, owner, client_ids):
    from brindle import plan_outbox

    me = ad.require_entitlement(ad._session(None, None)[1]).sub
    if not isinstance(client_ids, list) or not all(isinstance(key, str) for key in client_ids):
        raise ServiceError("invalid", "Expected a list of client IDs", 400)
    if me == owner:
        plan_outbox.acknowledge(db, me, doc_id, client_ids)
    return {}


_drain_lock = threading.Lock()
_draining: set[tuple[str, str, str]] = set()


def _claim_drain(key: tuple[str, str, str]) -> bool:
    with _drain_lock:
        if key in _draining:
            return False
        _draining.add(key)
        return True


def _release_drain(key: tuple[str, str, str]) -> None:
    with _drain_lock:
        _draining.remove(key)


def _spawn_delivery(work) -> None:
    threading.Thread(target=work, name="brindle-plan-delivery", daemon=True).start()


def _deliver_after_read(path, owner, doc, client, store, observed) -> None:
    key = (path, owner, doc)
    if not _claim_drain(key):
        return

    def work() -> None:
        try:
            if ad.require_entitlement(store).sub != owner:
                return
            db = DB(path)
            try:
                _deliver(db, owner, doc, client, store, observed=observed)
            finally:
                db.conn.close()
        except Exception:
            logging.getLogger(__name__).debug("Library plan delivery is still pending for %s", doc, exc_info=True)
        finally:
            _release_drain(key)

    try:
        _spawn_delivery(work)
    except RuntimeError:
        _release_drain(key)


def drain_pending(db, owner, client, store, *, org_id=None):
    """Deliver a signed-in reviewer's changes on the daemon's shared-plan sync pass."""
    _drain_visual_replies(db, owner, org_id, client, store)
    docs = db.conn.execute("SELECT doc FROM plan_outbox WHERE owner=? AND kind='plan' AND state='waiting' "
