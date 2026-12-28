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
from uuid import UUID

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
            "author_name": sd.written_name(r.get("author_name")), "from_supervisor": r.get("from_supervisor") is True}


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
           "author_name": sd.written_name(t.get("author_name")),
           "replies": [r for r in (_reply(x, me) for x in t.get("replies") or []) if r]}
    if t["kind"] == "suggestion":
        out.update(before=anchor.get("quote", ""), after=mask(t.get("after") or ""))
    by, name, at = sd.resolution(t)
    if by is not None or name is not None or at is not None:
        out.update(resolved_by=_who(by, me) if by is not None else None, resolved_by_name=name, resolved_at=at)
    return out


def _gate(view: dict, me: str) -> dict:
    """The review's standing as this account sees it, counted as the author's gate is: a version
    updated to match the code (the Library's ``as_built``) is ``closed``, with nothing to approve."""
    read = plans._review_rows(view)
    people, rules = read or ({}, [])
    as_built = view.get("as_built") is True
    if as_built:
        people, rules = dict.fromkeys(people, False), []
    asked: dict[str, float] = {}
    for t in view.get("threads") or []:
        if isinstance(t, dict) and sd.earlier_feedback(t, view):
            continue
        if isinstance(t, dict) and t.get("status") == "open" and not t.get("question") and isinstance(t.get("author"), str):
            asked[t["author"]] = max(asked.get(t["author"], 0.0), _at(t.get("at")))
    signed = plans._signed(view)
    rows, policies, required, met, unmet, changes = plans.tally(people, rules, signed, asked, read is not None, me)
    if read is None:
        state, reason = "waiting", "brindle can't read this plan's review state."
    elif as_built:
        state, reason = "closed", plans.AS_BUILT_REASON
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


def _history(view: dict) -> list[dict]:
    return [r for r in view.get("revisions") or [] if isinstance(r, dict) and isinstance(r.get("rev"), int)
            and r.get("source") in REVISION_SOURCES]


def _can_sign(view: dict, me: str) -> bool:
    """Use the Library's decision, or infer eligibility on older servers."""
    if "can_sign_off" in view:
        return view["can_sign_off"] is True
    history = _history(view)
    author = history[0].get("author") if history else view.get("author")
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
    history = _history(view)
    author = history[0].get("author") if history else view.get("author")
    threads = [t for t in (_thread(x, me) for x in view.get("threads") or []) if t]
    written = {}                                # the names the Library wrote win over the directory's
    for thread in threads:
        anchor = thread["anchor"]
        if anchor["kind"] == "diagram":
            anchor.pop("removed", None)
            anchor.pop("changed", None)
            figure = plan_docs._section(content, anchor.get("section"))
            if figure and figure["kind"] in plan_docs.DIAGRAMS:
                anchor.update(plan_docs._pin_where(sd._anchor(anchor, None) or {}, figure["markdown"], figure["kind"]))
        for row in [thread, *thread["replies"]]:
            if row["author"] == plan_docs.PERSON:
                row["author_name"] = None
                continue
            if row["author_name"]:
                written[row["author"]] = row["author_name"]
            else:
                row["author_name"] = (names or {}).get(row["author"], "A teammate")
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
        threads=threads, teammate_names={**(names or {}), **written},
        gate=_gate(view, me) if review else None, me=me,
        author=_who(author, me) if isinstance(author, str) else None,
        can_edit=_can(view, me, "can_edit"),     # may write in its live draft (the reader's Editing)
        can_comment=_can(view, me, "can_comment"), can_suggest=_can(view, me, "can_suggest"),
        can_sign_off=review and view.get("as_built") is not True and _can_sign(view, me),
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


def _deliver(db, me, doc_id, client, store, *, org_id, **options):
    from brindle import plan_outbox

    def call(path, payload):
        return _call_design(doc_id, "POST", path, payload, client, store)

    def load():
        return ad.api("GET", sd._path(doc_id), client=client, store=store)

    return plan_outbox.deliver(db, me, doc_id, call, load, org_id=org_id, **options)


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


def _deliver_after_read(path, owner, doc, client, store, observed, *, org_id) -> None:
    key = (path, owner, doc)
    if not _claim_drain(key):
        return

    def work() -> None:
        try:
            ent = ad.require_entitlement(store)
            if (ent.sub, ent.org_id) != (owner, org_id):
                return
            db = DB(path)
            try:
                _deliver(db, owner, doc, client, store, org_id=org_id, observed=observed)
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
                           "GROUP BY doc ORDER BY min(seq)", (owner,)).fetchall()
    for row in docs:
        key = (db.path, owner, row["doc"])
        if not _claim_drain(key):
            continue
        try:
            _deliver(db, owner, row["doc"], client, store, org_id=org_id)
        except RuntimeError:
            logging.getLogger(__name__).warning("Library plan delivery is still pending for %s", row["doc"])
        finally:
            _release_drain(key)
    _send_saved_questions(db, owner, org_id, client, store)


def _send_saved_questions(db: DB, owner: str, org_id: str | None, client, store) -> None:
    """Send each question the Library has saved and no supervisor was sent: one delivered from the
    outbox just now, or one whose daemon ended before the task its answer left behind had run."""
    from brindle import plan_outbox
    from brindle.pro import doc_questions

    for row in plan_outbox.undelivered_questions(db, owner):
        try:
            if row["visual"]:
                view = _call_design(row["doc"], "GET", "", None, client, store)
                _answer_visual(db, row["doc"], row["item"], view, owner, org_id, client, store)
            else:
                doc_questions.dispatch(db, row["doc"], row["item"], repo_root=row["repo"], client=client, store=store,
                                       expected_owner=owner)
        except Exception as e:  # noqa: BLE001 - the next pass tries again; a provider's words can hold credentials
            if isinstance(e, ad.Refused) and e.status in (403, 404) and e.code not in (None, "key_unavailable"):
                # This account can't read the design any more, so no later pass could deliver it either.
                db.conn.execute("INSERT INTO doc_questions (doc_id, thread_id, owner, state) VALUES (?,?,?,'unavailable')"
                                " ON CONFLICT(doc_id, thread_id, owner) DO UPDATE SET state='unavailable'"
                                " WHERE state='starting'", (row["doc"], row["item"], owner))
            logging.getLogger(__name__).debug("A question on design %s is not sent yet (%s)", row["doc"], type(e).__name__)


def _ask(doc_id: str, method: str, tail: str, body: dict | None, client, store) -> dict:
    from brindle import plan_outbox

    if method == "POST" and tail in ("/comments", "/suggestions", "/votes", "/sign-offs"):
        client, store = ad._session(client, store)
        ent = ad.require_entitlement(store)
        me = ent.sub
        with plan_outbox.destination() as (db, client_id, repo, legacy):
            view, items = _deliver(db, me, doc_id, client, store, org_id=ent.org_id,
                                   item=(client_id, tail, body, repo), legacy=legacy)
        if (body or {}).get("question"):
            return _question_view(doc_id, view, items, me, client, store)
        if view is None:
            return {"id": doc_id, "me": me, "outbox": items}
        return {**_write_view(doc_id, view, me, client, store), "outbox": items}
    return _asked(doc_id, lambda call: call(method, tail, body), client, store)


def _question_view(doc_id: str, view: dict | None, items: list[dict], me: str, client, store) -> dict:
    """The design a question was saved on, or its receipt alone: it is saved even when the design
    the Library answered with can't be shown, and an error would have the app ask it again."""
    receipt = {"id": doc_id, "me": me, "outbox": items}
    if view is None:
        return receipt
    try:
        return {**_write_view(doc_id, view, me, client, store), "outbox": items}
    except (RuntimeError, ValueError):
        return receipt


def _call_design(doc_id: str, method: str, tail: str, body: dict | None, client, store) -> dict:
    """One Library call under the design. A pin an older Library rejects is sent
    again on the whole figure, so the comment itself still arrives."""
    path, keys = sd._path(doc_id, tail), None
    if body and "idempotency_key" in body:
        body = dict(body)
        client_id = body.pop("idempotency_key")
        try:
            parsed = UUID(client_id) if isinstance(client_id, str) else None
        except ValueError:
            parsed = None
        if parsed is None or client_id.lower() not in (parsed.hex, str(parsed)):
            raise ad.Refused("The change needs a UUID client ID.", 422, "invalid_key")
        # The outbox keeps this ID across attempts. Masking it would give every
        # write the same key and cause the Library to drop distinct changes.
        keys = {"idempotency_key": client_id}
    status, resp = ad._call(method, path, body, client=client, store=store, keys=keys)
    pin = (body or {}).get("anchor") or {}
    if tail == "/comments" and sd._refused_pin(status, resp, pin):
        body = {**body, "anchor": {"kind": "diagram", "section": pin.get("section")}}
        status, resp = ad._call(method, path, body, client=client, store=store, keys=keys)
    if status != 200:
        raise ad.Refused.from_response(status, resp, body)
    return resp if isinstance(resp, dict) else {}


def _asked(doc_id: str, work, client, store) -> dict:
    """The design as ``work`` leaves it: ``work(call)`` makes its Library calls
    with ``call(method, tail, body)``, under the design, and returns the view."""
    client, store = ad._session(client, store)
    me = ad.require_entitlement(store).sub
    view = work(lambda method, tail, body=None: _call_design(doc_id, method, tail, body, client, store))
    return _write_view(doc_id, view, me, client, store)


def _write_view(doc_id: str, view: dict, me: str, client, store) -> dict:
    if "rev" not in view and isinstance(view.get("access_request"), dict):
        # Someone who may not read the design is told only that they asked (UC-36).
        return {"id": doc_id, "me": me, "access_request": view["access_request"]}
    names = sd.member_names(doc_id, client=client, store=store) if _can(view, me, "can_edit") else None
    return _dto(doc_id, _titled(doc_id, view, client, store), me, names=names)


def _rev(rev: Any) -> int:
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "name the revision on screen", 400)
    return rev


def _text(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ServiceError("invalid", "write something first", 400)
    return text


def mark_reply_questions(design: dict, question_ids: set[int]) -> None:
    """Add the local question flag to replies in the desktop reader's DTO."""
    for thread in design.get("threads") or []:
        for reply in thread.get("replies") or []:
            if reply["id"] in question_ids and reply["author"] == plan_docs.PERSON and not reply["from_supervisor"]:
                reply["question"] = True


def read(doc_id: str, *, client=None, store=None, db=None) -> dict:
    """The design as this account may read it now."""
    from brindle import plan_outbox

    client, store = ad._session(client, store)
    ent = ad.require_entitlement(store)
    me = ent.sub

    def load():
        return ad.api("GET", sd._path(doc_id), client=client, store=store)

    items = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        title = pool.submit(copy_context().run, _title, doc_id, client, store)
        if db is None:
            view = load()
        else:
            view, items = plan_outbox.read_design(db, me, doc_id, load)
        # The design carries the current permission. The directory requires edit access.
        names = sd.member_names(doc_id, client=client, store=store) if _can(view, me, "can_edit") else None
        if not (isinstance(view.get("title"), str) and view["title"].strip()) and (name := title.result()):
            view = {**view, "title": name}
    design = {**_dto(doc_id, view, me, names=names), **({"outbox": items} if items else {})}
    if db is not None:
        pending = {row["thread_id"] for row in db.conn.execute(
            "SELECT thread_id FROM doc_questions WHERE doc_id=? AND owner=?"
            " AND state IN ('starting','waiting','sent','reminded','answering','closing')",
            (doc_id, me))}
        if pending:
            mark_reply_questions(design, pending)
    if db is not None and any(item["state"] in ("waiting", "unconfirmed") for item in items):
        # The receipt snapshot precedes this Library read. A later change needs its own evidence.
        observed = {item["client_id"]: view for item in items if item["state"] == "unconfirmed"}
        _deliver_after_read(db.path, me, doc_id, client, store, observed, org_id=ent.org_id)
    return design


def read_captured(doc_id: str, client, token) -> tuple[int, dict]:
    """Read just the Library design with the review feed's captured credential."""
    status, view = client.call("GET", sd._path(doc_id), None, token=token)
    return status, view if isinstance(view, dict) else {}


def request_access(doc_id: str, role: Any, sub: str | None = None, *, action: str = "grant",
                   client=None, store=None, expect=None) -> dict:
    """Ask as the signed-in reader, or grant a request as its author; the Library checks both."""
    if role not in ("comment", "edit"):
        raise ServiceError("invalid", "request comment or edit access", 400)
    if action not in ("grant", "decline"):
        raise ServiceError("invalid", "grant or decline the access request", 400)
    tail = "/access-requests" + (f"/{quote(sub, safe='')}/{action}" if sub is not None else "")
    client, store = ad._session(client, store)
    me = ad.require_entitlement(store).sub
    view = ad.api("POST", sd._path(doc_id, tail), {"role": role}, client=client, store=store, expect=expect)
    return _write_view(doc_id, view, me, client, store)


def _str(raw: Any) -> str:
    return raw if isinstance(raw, str) else ""


def _person(raw: Any) -> dict | None:
    """One row of the Library's people search as the share panel reads it, or
    None for a row nobody could be added by (no account id). A field an older
    Library doesn't send takes its empty value, and a plan role a newer one
    names that this brindle doesn't know reads as none (``on_plan`` still
    says they have it): one such row must never fail the whole search."""
    if not isinstance(raw, dict) or not _str(raw.get("id")):
        return None
    sub, email, role = raw["id"], _str(raw.get("email")), raw.get("on_plan_role")
    teams = raw.get("teams") if isinstance(raw.get("teams"), list) else []
    return {"id": sub, "display_name": _str(raw.get("display_name")).strip() or email or sub, "email": email,
            "teams": [{"id": t["id"], "name": _str(t.get("name")) or t["id"]} for t in teams
                      if isinstance(t, dict) and _str(t.get("id"))],
            "role": _str(raw.get("role")),
            "on_plan": raw["on_plan"] if isinstance(raw.get("on_plan"), bool) else bool(role),
            "on_plan_role": role if role in ON_PLAN_ROLES else None}


def people(doc_id: str, filters: dict, *, client=None, store=None) -> dict:
    """Search people the Library says can already read this design, or with
    ``include_unshared`` also the org's members who could be given it."""
    client, store = ad._session(client, store)
    ad.require_entitlement(store)
    query = urlencode({k: v for k, v in filters.items() if k in ("q", "team", "role", "on_plan", "include_unshared")})
    got = ad.api("GET", sd._path(doc_id, "/people") + (f"?{query}" if query else ""), client=client, store=store)
    rows = got.get("people") if isinstance(got.get("people"), list) else []
    return SharePeopleDTO.model_validate({"people": [p for p in map(_person, rows) if p]}).model_dump()


def reviewer(doc_id: str, sub: str, required: bool | None, *, client=None, store=None) -> dict:
    """Change one person without replacing anyone else's invitation."""
    if required is None:
        return _ask(doc_id, "DELETE", f"/reviewers/{quote(sub, safe='')}", None, client, store)
    return _asked(doc_id, lambda call: sd.ask_to_sign(call, sub, required), client, store)


def timeline(doc_id: str, *, client=None, store=None) -> dict:
    """Read the Library's retained revision metadata and sign-offs without keeping a copy."""
    client, store = ad._session(client, store)
    me = ad.require_entitlement(store).sub
    view = ad.api("GET", sd._path(doc_id), client=client, store=store)
    revisions, sign_offs, requests = view.get("revisions"), view.get("sign_offs"), view.get("change_requests")
    events = [{"id": f"revision:{r['rev']}", "kind": "revision", "actor": _who(r.get("author"), me),
               "rev": r["rev"], "version": None, "at": _at(r.get("at")),
               "source": r.get("source"), "changed": r.get("changed") or []}
              for r in (revisions if isinstance(revisions, list) else [])
              if isinstance(r, dict) and isinstance(r.get("rev"), int)]
    events += [{"id": f"freeze:{e['rev']}", "kind": "freeze", "actor": e["actor"], "rev": e["rev"], "at": e["at"],
                "version": sd.approval_number(view.get("versions"), e["rev"])}
               for e in events if e["source"] == "freeze"]
    events += [{"id": f"sign_off:{s['rev']}:{s['sub']}", "kind": "sign_off", "actor": _who(s["sub"], me),
                "rev": s["rev"], "version": None, "at": _at(s.get("at"))}
               for s in (sign_offs if isinstance(sign_offs, list) else [])
               if isinstance(s, dict) and isinstance(s.get("rev"), int) and isinstance(s.get("sub"), str)]
    # From the Library's durable change_requests events: a resolved request stays in history.
    events += [{"id": f"changes:{e['thread']}", "kind": "changes", "actor": _who(e["by"], me),
                "rev": e["rev"], "version": None, "at": _at(e.get("at"))}
               for e in (requests if isinstance(requests, list) else [])
               if isinstance(e, dict) and isinstance(e.get("rev"), int) and isinstance(e.get("by"), str)
               and isinstance(e.get("thread"), int)]
    return {"events": sorted(events, key=lambda e: (e["at"], e["id"]), reverse=True)}


def comparison(doc_id: str, rev: int, against: int | None = None, *, client=None, store=None) -> dict:
    """Fetch immutable Library revisions under this account's current access checks.

    ``against`` names the baseline; without it, the revision retained before ``rev``."""
    client, store = ad._session(client, store)
    ad.require_entitlement(store)
    view = ad.api("GET", sd._path(doc_id), client=client, store=store)
    listed = [r["rev"] for r in view.get("revisions") or [] if isinstance(r, dict) and isinstance(r.get("rev"), int)]
    retained = [n for n in listed if n < rev]

    def revision(n: int) -> dict:
        content = ad.api("GET", sd._path(doc_id, f"/revisions/{n}"), client=client, store=store)
        return {"rev": n, **sd._readable(content)}

    if against is not None:
        current = revision(rev)
        if against not in listed:
            raise ServiceError("not_found", "no such revision", 404)
        plan_docs.require_earlier(rev, against)
        return plan_docs.compare_revisions(current, revision(against))
    return plan_docs.compare_revisions(revision(rev), revision(max(retained)) if retained else None)


def restore(doc_id: str, rev: Any, from_rev: Any, *, client=None, store=None) -> dict:
    """Restore through the Library with the same head check as an ordinary revision."""
    rev = _rev(rev)
    from_rev = plan_docs.restore_source(rev, from_rev)
    client, store = ad._session(client, store)
    me = ad.require_entitlement(store).sub
    view = ad.api("GET", sd._path(doc_id), client=client, store=store)
    if not _can(view, me, "can_edit"):
        raise ServiceError("forbidden", "Editing access is required to restore a revision.", 403)
    live = isinstance(view.get("draft"), dict) and plan_docs.live_restore(view)
    plan_docs.require_revision_write(view.get("draft"), restoring_live=live)
    if view["rev"] != rev:
        raise ServiceError("stale", "The Library has moved on. Read the plan again before restoring.", 409)

    def write(tail, body):
        return ad._call("POST", sd._path(doc_id, tail), {"rev": rev, **body}, client=client, store=store)

    if live:     # into the open draft: the Library makes the revision from the earlier one itself
        status, restored = write("/restore", {"from_rev": from_rev})
    else:
        old = ad.api("GET", sd._path(doc_id, f"/revisions/{from_rev}"), client=client, store=store)
        status, restored, _ = sd._write_revision(write, old, client)
    if status != 200:
        raise ad.Refused.from_response(status, restored)
    return _dto(doc_id, _titled(doc_id, restored, client, store), me)


def _comment_body(rev: Any, anchor: Any, text: Any, *, question: bool) -> dict:
    if not isinstance(anchor, dict):
        raise ServiceError("invalid", "a comment is anchored on part of the plan", 400)
    return {"rev": _rev(rev), "anchor": anchor, "text": _text(text), **({"question": True} if question else {})}


def comment(doc_id: str, rev: Any, anchor: Any, text: Any, *, question: bool = False, request_changes: bool = False,
            client=None, store=None) -> dict:
    """A comment on the revision on screen, optionally a change request or a question for the supervisor."""
    body = _comment_body(rev, anchor, text, question=question)
    if request_changes:
        body["request_changes"] = True
    return _ask(doc_id, "POST", "/comments", body, client, store)


def ask_visual(db: DB, doc_id: str, rev: Any, anchor: Any, text: Any, *,
               client=None, store=None) -> tuple[dict, Callable[[], None] | None]:
    """Answer in the Library view, with a completion callback if the reply could not be confirmed."""
    from brindle import plan_outbox

    client, store = ad._session(client, store)
    ent = ad.require_entitlement(store)
    body = {**_comment_body(rev, anchor, text, question=True), "visual": True}
    with plan_outbox.destination() as (_, client_id, repo, legacy):
        view, items = _deliver(db, ent.sub, doc_id, client, store, org_id=ent.org_id,
                               item=(client_id, "/comments", body, repo), legacy=legacy)
    thread_id, finish = plan_outbox.saved_question(db, ent.sub, doc_id, client_id), None
    if view is not None and thread_id is not None:
        view, finish = _answer_visual(db, doc_id, thread_id, view, ent.sub, ent.org_id, client, store)
    # Without its thread yet, or sent again after it was saved: the Library sync answers it if that is still owed.
    return _question_view(doc_id, view, items, ent.sub, client, store), finish


def _answer_visual(db: DB, doc_id: str, thread_id: int, view: dict, owner: str, org_id: str | None,
                   client, store) -> tuple[dict, Callable[[], None] | None]:
    """Answer a saved ask for a visual, once: the design as it is then, with a callback if the
    reply could not be confirmed."""
    from brindle.pro import doc_questions

    thread = doc_questions._question(view, thread_id, owner)
    supervisor, answer = _shared_visual_answer(db, doc_id, view, thread, owner, org_id)
    with db.tx() as c:
        if not c.execute("INSERT OR IGNORE INTO doc_questions (doc_id, thread_id, owner, state)"
                         " VALUES (?,?,?,'answered')", (doc_id, thread_id, owner)).rowcount:
            return view, None
        # The normal Library sync can finish delivery even if the request's callback cannot run.
        owed = c.execute(
            "INSERT INTO doc_visual_replies (doc_id, owner, org_id, thread_id, question, attempted_answer)"
            " VALUES (?,?,?,?,?,?)",
            (doc_id, owner, org_id, thread_id, mask(thread.get("text") or ""), answer),
        ).lastrowid
    finish = partial(_finish_visual_after_response, db.path, owed)
    key = (db.path, owner, f"visual:{owed}")
    if not _claim_drain(key):
        return view, finish     # the sync pass has it already
    try:
        _require_question_account(store, owner, org_id)
        view = _call_design(doc_id, "POST", "/comments", {
            "rev": view["rev"], "parent": thread_id, "text": answer, "from_supervisor": supervisor,
        }, client, store)
        db.conn.execute("DELETE FROM doc_visual_replies WHERE id=?", (owed,))
        return view, None
    except Exception:
        return view, finish     # Recheck the Library after the response before posting a terminal reply.
    finally:
        _release_drain(key)


def _shared_visual_answer(db: DB, doc_id: str, view: dict, thread: dict, owner: str,
                          org_id: str | None) -> tuple[bool, str]:
    try:
        # Only the author's own share binds the Library document to a local session.
        if owner and view.get("author") == owner:
            share = sd.plan_share_for_doc(db.conn, doc_id, owner, allow_retained=True)
            if share is not None and share["org_id"] in (None, org_id):
                root = db.conn.execute("SELECT p.root_id FROM plans p JOIN agents a ON a.id=p.root_id"
                                       " WHERE p.id=?", (share["plan_id"],)).fetchone()
                if root:
                    author, answer = plan_docs.visual_answer(db, root["root_id"], sd._readable(view),
                                                             _anchor(thread.get("anchor")) or {}, thread["text"])
                    return author == plan_docs.SUPERVISOR, answer
    except Exception as e:
        logging.getLogger(__name__).warning("Could not look up a shared plan visual (%s)", type(e).__name__)
    return False, plan_docs.VISUAL_UNAVAILABLE


def _require_question_account(store, owner: str, org_id: str | None) -> None:
    current = ad.require_entitlement(store)
    if (current.sub, current.org_id) != (owner, org_id):
        raise ServiceError("forbidden", "the signed-in account changed", 403)


def _finish_visual_after_response(path: str, owed: int) -> None:
    from brindle import spawn

    try:
        with spawn.after_response():
            client, store = ad._session()
            ent = ad.require_entitlement(store)
            db = DB(path)
            try:
                _drain_visual_replies(db, ent.sub, ent.org_id, client, store, owed=owed)
            finally:
                db.conn.close()
    except Exception as e:
        logging.getLogger(__name__).debug("Shared visual reply deferred (%s)", type(e).__name__)


def _drain_visual_replies(db: DB, owner: str, org_id: str | None, client, store, *, owed: int | None = None) -> None:
    rows = db.conn.execute("SELECT id FROM doc_visual_replies WHERE owner=? AND org_id IS ? AND (? IS NULL OR id=?)",
                           (owner, org_id, owed, owed)).fetchall()
    for row in rows:
        key = (db.path, owner, f"visual:{row['id']}")
        if not _claim_drain(key):
            continue
        try:
            pending = db.conn.execute("SELECT * FROM doc_visual_replies WHERE id=?", (row["id"],)).fetchone()
            if pending is not None:
                _deliver_visual_reply(db, pending, client, store)
                db.conn.execute("DELETE FROM doc_visual_replies WHERE id=?", (row["id"],))
        except Exception as e:
            logging.getLogger(__name__).debug("Shared visual reply deferred (%s)", type(e).__name__)
        finally:
            _release_drain(key)


def _deliver_visual_reply(db: DB, pending, client, store) -> None:
    from brindle.pro import doc_questions

    doc_id, owner, org_id = pending["doc_id"], pending["owner"], pending["org_id"]
    _require_question_account(store, owner, org_id)
    view = _call_design(doc_id, "GET", "", None, client, store)
    thread_id = pending["thread_id"]
    if thread_id is None:
        thread_id = asked_thread(view, pending["question"], author=owner)
        if thread_id is None:
            raise RuntimeError("the Library did not return the saved visual question")
        db.conn.execute("UPDATE doc_visual_replies SET thread_id=? WHERE id=?", (thread_id, pending["id"]))
    thread = doc_questions._question(view, thread_id, owner)
    unavailable = plan_docs.VISUAL_UNAVAILABLE
    if any(r.get("author") == owner and r.get("text") in (pending["attempted_answer"], unavailable)
           for r in thread.get("replies") or [] if isinstance(r, dict)):
        return  # The Library may have saved the reply before its response was lost.
    _require_question_account(store, owner, org_id)
    _call_design(doc_id, "POST", "/comments", {
        "rev": view["rev"], "parent": thread_id, "text": unavailable, "from_supervisor": False,
    }, client, store)


def reply(doc_id: str, rev: Any, parent: Any, text: Any, *, question: bool = False, client=None, store=None) -> dict:
    if not isinstance(parent, int):
        raise ServiceError("invalid", "a reply names its thread", 400)
    # The Library itself stores a question here as a plain reply: the outbox keeps the flag.
    body = {"rev": _rev(rev), "parent": parent, "text": _text(text), **({"question": True} if question else {})}
    return _ask(doc_id, "POST", "/comments", body, client, store)


def suggest(doc_id: str, rev: Any, section: Any, start: Any, before: Any, after: Any, text: Any = "", *,
            client=None, store=None) -> dict:
    """``before`` at ``start`` of ``section`` becomes ``after``; an empty ``before`` inserts."""
    if not isinstance(section, str) or not isinstance(start, int) or not isinstance(before, str) or not isinstance(after, str):
        raise ServiceError("invalid", "a suggestion names a section, a place and the new text", 400)
    body = {"rev": _rev(rev), "section": section, "start": start, "before": before, "after": after,
            "text": text if isinstance(text, str) else ""}
    return _ask(doc_id, "POST", "/suggestions", body, client, store)


def act(doc_id: str, thread: int, rev: Any, action: Any, *, client=None, store=None) -> dict:
    """Resolve or reopen a comment; accepting a suggestion changes the text and isn't offered here."""
    if action not in THREAD_ACTIONS:
        raise ServiceError("invalid", "this reader can only resolve or reopen a thread", 400)
    return _ask(doc_id, "POST", f"/threads/{thread}", {"rev": _rev(rev), "action": action}, client, store)


def vote(doc_id: str, rev: Any, decision: Any, option: Any, *, client=None, store=None) -> dict:
    return _ask(doc_id, "POST", "/votes", {"rev": _rev(rev), "decision": decision, "option": option}, client, store)


def add_answer(doc_id: str, rev: Any, decision: Any, text: Any, *, client=None, store=None) -> dict:
    """This account's own answer on a decision, and its pick of it (brindle.plan_answers)."""
    from brindle import plan_answers

    rev, text = _rev(rev), plan_answers._text(text)
    answer_id = plan_answers.new_id()
    client, store = ad._session(client, store)
    ad.api("POST", sd._path(doc_id, "/answers"), {"rev": rev, "decision": decision, "id": answer_id, "text": text},
           client=client, store=store)
    return vote(doc_id, rev, decision, answer_id, client=client, store=store)


def _answer_id(answer_id: Any) -> str:
    from brindle import plan_answers

    if not isinstance(answer_id, str) or not plan_answers.ID.fullmatch(answer_id):
        raise ServiceError("invalid", "name one of the answers on this plan", 400)
    return answer_id


def edit_answer(doc_id: str, rev: Any, answer_id: Any, text: Any, *, client=None, store=None) -> dict:
    """Reword this account's own answer; the Library refuses once someone else picked it (409 picked)."""
    from brindle import plan_answers

    return _ask(doc_id, "PUT", f"/answers/{_answer_id(answer_id)}", {"rev": _rev(rev), "text": plan_answers._text(text)},
                client, store)


def remove_answer(doc_id: str, rev: Any, answer_id: Any, *, client=None, store=None) -> dict:
    return _ask(doc_id, "DELETE", f"/answers/{_answer_id(answer_id)}?{urlencode({'rev': _rev(rev)})}", None,
                client, store)


def sign_off(doc_id: str, rev: Any, *, client=None, store=None) -> dict:
    """This account's sign-off on the revision (or frozen version) on screen. The Library's 409
    ``not_a_version`` (what was signed isn't its latest version) is answered as
    shared_docs.sign_off answers it: the design is read again and the sign-off refused as stale,
    naming the revision to read now."""
    try:
        return _ask(doc_id, "POST", "/sign-offs", {"rev": _rev(rev)}, client, store)
    except ad.Refused as e:
        sd.stale_if_not_a_version(e, lambda: _rev_now(doc_id, client, store))
        raise


def _rev_now(doc_id: str, client, store) -> int | None:
    """A newer version of ``doc_id`` is out for sign-off: the design's revision to read now (a read
    that fails names none: the stale answer still stands)."""
    client, store = ad._session(client, store)
    try:
        now = ad.api("GET", sd._path(doc_id), client=client, store=store).get("rev")
    except Exception:  # noqa: BLE001 - unknown: the reader reads the design again anyway
        logging.getLogger(__name__).info("brindle: couldn't read design %s after the Library named a newer version",
                                         doc_id, exc_info=True)
        return None
    return now if type(now) is int else None


def asked_thread(view: dict, text: str, *, author: str) -> int | None:
    """This account's newest question with ``text`` in a Library view, for a visual reply an
    earlier brindle still owes with no thread id. A question sent now is found by its outbox row."""
    text = mask(text)
    return max((t["id"] for t in view.get("threads") or [] if isinstance(t, dict) and t.get("question") is True
                and isinstance(t.get("id"), int) and t.get("author") == author
                and mask(t.get("text") or "") == text), default=None)


# -- a design opened from its share link (the app's brindle://plan/… deep link) -------------------------

# A share link's token: dsl_ and 43 URL-safe characters (docs/share-links-api.md in pawdelta-web).
LINK_TOKEN = re.compile(r"dsl_[A-Za-z0-9_-]{43}")
# A Library document id, as a link names it for a reader the design is also shared with.
DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
LINK_REFUSALS = ("sign_in_required", "org_only", "team_only", "share_links_off", "sso_required")
NO_LINK = "This link doesn't open a plan for this account. It may have been turned off or replaced."


def link_id(token: str) -> str:
    """What the app keys a link's design by: never the token itself, which is the link's whole secret."""
    return "link_" + hashlib.sha256(token.encode()).hexdigest()[:16]


def _signed_in(store) -> str:
    """This account's id, before anything is sent: a link opens for whoever is signed in, on any plan."""
    from brindle import airgap, keystore
    from brindle.pro import license

    if airgap.enabled():
        raise ServiceError("air_gapped", "air-gap mode is on: brindle sends nothing, so it can't open this link", 403)
    try:
        return license.current(refresh=False, store=store).sub
    except license.LicenseError as e:
        if isinstance(e.__cause__, keystore.KeychainReadBlocked):
            raise e.__cause__
        raise ServiceError("signed_out", "sign in to brindle to open this link", 402) from e


def _link_refused(status: int, resp: dict) -> ServiceError | ad.Refused:
    refused = ad.Refused.from_response(status, resp)
    if 400 <= status < 500 and refused.code in LINK_REFUSALS:
        return ad.Refused(str(refused), 403, refused.code)
    if refused.code == "key_unavailable":
        return refused
    if status in (403, 404):
        return ServiceError("not_found", NO_LINK, 404)
    if status == 429:
        return ad.Refused("HTTP 429", status, "rate_limited")
    return refused


def read_link(token: Any, *, client=None, store=None) -> dict:
    """The design a share link opens, read through the link as the account
    signed in now: the Library runs the link's own checks (revoked, the org's
    policy, an org or team scope), the same as for the link's web page, so
    this opens nothing the browser wouldn't. Read only: no comments, votes or
    sign-offs from here, and nothing is kept. When the Library names the
    design (it does only for someone the design is shared with), it opens in
    the shared reader with what this account may do there (:func:`_as_member`)."""
    from brindle.pro import auth

    if not isinstance(token, str) or not LINK_TOKEN.fullmatch(token):
        raise ServiceError("invalid_link", "that isn't a brindle plan link", 400)
    client, store = ad._session(client, store)
    me = _signed_in(store)
    status, resp = auth.authed(client, store, "GET", f"/share-links/{token}/design")
    resp = resp if isinstance(resp, dict) else {}
    if status != 200:
        raise _link_refused(status, resp)
    doc_id = resp.get("doc_id")
    if doc_id is not None:
        if not isinstance(doc_id, str) or not DOC_ID.fullmatch(doc_id):
            raise ServiceError("upstream", "the Library named a plan brindle can't read", 502)
        member = _as_member(doc_id, resp.get("title"), client, store)
        if member is not None:
            return member
    view = {**resp, "can_edit": False, "can_comment": False, "can_suggest": False}
    return _dto(link_id(token), view, me, review=False)


def _as_member(doc_id: str, title: Any, client, store) -> dict | None:
    """The design a link named for someone it is also shared with (through a
    scope or a reviewer grant): the Library names it only for them. It opens
    in the shared reader, as the Library's own design view says this account
    may use it, never more. A refusal there is a not-found, as on the web.
    None when this account has no Library here (no Team plan): the link's own
    read-only view, which the link already allows."""
    try:
        me = ad.require_entitlement(store).sub
    except ad.NotEntitled:
        return None
    try:
        view = ad.api("GET", sd._path(doc_id), client=client, store=store)
    except ad.Refused as e:
        if e.status in (403, 404):
            raise ServiceError("not_found", NO_LINK, 404) from e
        raise
    named = {**view, "title": title} if isinstance(title, str) and title.strip() else view
    names = sd.member_names(doc_id, client=client, store=store) if _can(view, me, "can_edit") else None
    return _dto(doc_id, _titled(doc_id, named, client, store), me, names=names)
