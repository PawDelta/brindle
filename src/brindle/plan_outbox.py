"""Ordered delivery of one account's changes to a shared Library plan."""

import json
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from brindle import airgap, config
from brindle.db import DB
from brindle.pro.analysis_docs import FIREWALL, Refused, firewall_refused
from brindle.redact import mask, mask_data
from brindle.service.errors import ServiceError, network_error

current = ContextVar("plan_outbox", default=None)
_locks = [threading.Lock() for _ in range(64)]


class AccessLost(Refused):
    def __init__(self, refusal, receipts, unconfirmed):
        super().__init__(str(refusal), refusal.status, refusal.code)
        self.receipts = receipts
        self.unconfirmed = unconfirmed


@contextmanager
def writing(db, client_id, repo):
    legacy = client_id is None
    if client_id is None:
        client_id = uuid4().hex
    if not isinstance(client_id, str) or not 1 <= len(client_id) <= 128:
        raise ServiceError("invalid", "The change needs a valid client id.")
    token = current.set((db, client_id, repo, legacy))
    try:
        yield
    finally:
        current.reset(token)


@contextmanager
def destination():
    if active := current.get():
        yield active
        return
    db = DB()
    try:
        yield db, uuid4().hex, None, True
    finally:
        db.conn.close()


_PIN = {"node", "point", "src"}


def _matching_ids(view, owner, tail, body):
    """Matching Library thread or reply IDs, scoped to this author and anchor."""
    matches = set()
    for thread in view.get("threads") or []:
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), int):
            continue
        if "parent" in body:
            if thread.get("id") == body["parent"]:
                matches.update(r["id"] for r in thread.get("replies") or []
                               if isinstance(r, dict) and isinstance(r.get("id"), int)
                               and r.get("author") == owner and r.get("text") == body["text"])
            continue
        if thread.get("author") != owner or thread.get("rev") != body["rev"]:
            continue
        anchor = thread.get("anchor") or {}
        if not isinstance(anchor, dict):
            continue
        if tail == "/suggestions":
            if (thread.get("kind") == "suggestion" and thread.get("after") == body["after"]
                    and all(anchor.get(k) == body[v] for k, v in
                            (("section", "section"), ("start", "start"), ("quote", "before")))):
                matches.add(thread["id"])
            continue
        want = body["anchor"]
        if want.get("kind") == "diagram" and not _PIN.intersection(anchor):
            # An older Library took the comment on the whole figure.
            want = {k: v for k, v in want.items() if k not in _PIN}
        if (thread.get("kind") == "comment" and thread.get("text") == body["text"]
                and bool(thread.get("request")) == bool(body.get("request_changes"))
                and all(anchor.get(k) == v for k, v in want.items())):
            matches.add(thread["id"])
    return matches


def _unclaimed_matches(conn, owner, doc, tail, body, view, prior_match):
    candidates = {i for i in _matching_ids(view, owner, tail, body) if i > prior_match}
    if candidates:
        assigned = conn.execute(
            "SELECT json_extract(payload,'$.thread_item') FROM plan_outbox WHERE owner=? AND doc=? "
            "AND state='sent' AND json_extract(payload,'$.parent') IS ?", (owner, doc, body.get("parent")))
        candidates.difference_update(r[0] for r in assigned)
    return candidates


def _read_for_delivery(db, owner, doc, load):
    try:
        return load()
    except Refused as exc:
        if exc.code == "key_unavailable" or not (exc.status == 404 or (exc.status == 403 and exc.code)):
            raise
        with db.tx() as tx:
            tx.execute("UPDATE plan_outbox SET state='refused', code='forbidden' "
                       "WHERE owner=? AND doc=? AND state='waiting' AND attempted=0", (owner, doc))
            refused, unconfirmed = [], []
            for row in tx.execute(
                "SELECT state,client_id,tail,json_extract(payload,'$.rev') AS rev FROM plan_outbox "
                "WHERE owner=? AND doc=? AND state IN ('refused','waiting','unconfirmed') ORDER BY seq", (owner, doc)
            ):
                receipts = refused if row["state"] == "refused" else unconfirmed
                receipts.append({k: row[k] for k in ("client_id", "tail", "rev")})
        if refused or unconfirmed:
            raise AccessLost(exc, refused, unconfirmed) from exc
        raise


def read_design(db, owner, doc, load):
    """Read the Library's current design without waiting for queued writes."""
    # Take the receipt snapshot first so a concurrent write cannot appear sent
    # alongside a design fetched before that write reached the Library.
    items = _items(db.conn, owner, doc)
    return _read_for_delivery(db, owner, doc, load), items


def deliver(db, owner, doc, send, load, *, item=None, legacy=False, observed=None):
    """Persist before sending. A read can supply evidence keyed by its unconfirmed client IDs."""
    conn = db.conn
    observed = observed or {}
    if item:
        client_id, tail, body, repo = item
        conn.execute(
            "INSERT INTO plan_outbox(owner,doc,client_id,tail,payload,repo) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(owner,doc,client_id) DO NOTHING",
            (owner, doc, client_id, tail, json.dumps(mask_data(body)), repo),
        )
    with _locks[hash((db.path, owner, doc)) % len(_locks)]:
        view = features = None
        for row in conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND state IN ('waiting','unconfirmed') ORDER BY seq",
                                (owner, doc)).fetchall():
            unconfirmed = row["state"] == "unconfirmed"
            prior_read = observed.get(row["client_id"]) if unconfirmed else None
            if unconfirmed and (row["keyed"] or (view is None and prior_read is None)):
                continue
            body = mask_data(json.loads(row["payload"]))
            if row["repo"]:
                config.load_repo_config(row["repo"])
            if airgap.enabled():
                break
            tail = row["tail"]
            if not unconfirmed and features is None and (row["attempted"] or tail in ("/comments", "/suggestions")):
                try:
                    view = _read_for_delivery(db, owner, doc, load)
                except Exception as exc:
                    if network_error(exc):
                        break
                    raise
                features = view.get("features") or []
            evidence = prior_read if view is None else view
            try:
                already_saved = False
                prior_match = row["prior_match"]
                keyed = False
                if tail in ("/comments", "/suggestions"):
                    feature = "comment_idempotency" if tail == "/comments" else "suggestion_idempotency"
                    keyed = bool(row["keyed"]) if row["attempted"] else feature in features
                    if not row["attempted"]:
                        prior_match = max(_matching_ids(evidence, owner, tail, body), default=-1)
                    elif not keyed:
                        candidates = _unclaimed_matches(conn, owner, doc, tail, body, evidence, prior_match)
                        if len(candidates) > 1:
                            conn.execute("UPDATE plan_outbox SET state='unconfirmed' WHERE seq=?", (row["seq"],))
                            continue
                        already_saved = bool(candidates)
                    if keyed:
                        if feature not in features:
                            # Resume in order once the Library accepts the original key again.
                            if row["state"] == "waiting":
                                break
                            continue
                        body["idempotency_key"] = row["client_id"]
                elif row["attempted"] and tail == "/sign-offs":
                    already_saved = any(isinstance(s, dict) and s.get("sub") == owner and s.get("rev") == body["rev"]
                                        for s in evidence.get("sign_offs") or [])
                elif row["attempted"] and tail == "/votes" and evidence.get("rev") == body["rev"]:
                    already_saved = any(d.get("id") == body["decision"] and
                                        owner in (d.get("votes") or {}).get(body["option"], [])
                                        for d in evidence.get("decisions") or [] if isinstance(d, dict))
                if not already_saved and unconfirmed:
                    # The replay was refused. Later reads may still confirm the original POST.
                    continue
                if not already_saved:
                    if not row["attempted"]:
                        # Record the replay evidence before the POST can reach the Library.
                        if not conn.execute("UPDATE plan_outbox SET attempted=1, prior_match=?, keyed=? "
                                            "WHERE seq=? AND state='waiting'",
                                            (prior_match, keyed, row["seq"])).rowcount:
                            continue  # A concurrent access check refused this unsent change.
                    view = evidence = send(tail, body)
            except Exception as exc:
                if network_error(exc):
                    break
                if not isinstance(exc, Refused) or exc.status not in (400, 403, 404, 409, 422):
                    raise
                reason = {403: "forbidden", 404: "forbidden", 409: "stale"}.get(exc.status, "invalid")
                state = "unconfirmed" if row["attempted"] else "refused"
                if firewall_refused(exc.status, {"error": exc.code}):
                    # The firewall refused its content before the Library read it: never saved, and
                    # it would be refused again. Kept, with its text, for the person to see.
                    reason, state = FIREWALL, "refused"
                conn.execute("UPDATE plan_outbox SET state=?, code=? WHERE seq=?", (state, reason, row["seq"]))
                if legacy and item and item[0] == row["client_id"]:
                    raise
            else:
                # Keep the receipt and its target. The delivered text belongs in the Library.
                target = {k: body[k] for k in ("decision", "rev", "option", "parent", "request_changes") if k in body}
                if tail in ("/comments", "/suggestions") and not (keyed and row["attempted"]):
                    # A keyed replay acknowledges this client ID, but its response is a whole
                    # design. An identical newer thread might have been written elsewhere.
                    candidates = _unclaimed_matches(conn, owner, doc, tail, body, evidence, prior_match)
                    if len(candidates) == 1:
                        target["thread_item"] = candidates.pop()
                if tail in ("/votes", "/sign-offs"):
                    conn.execute("UPDATE plan_outbox SET state='sent',sent_at=0,payload='{}' "
                                 "WHERE owner=? AND doc=? AND tail=? AND seq<? AND state='refused' "
                                 "AND json_extract(payload,'$.decision') IS ? AND json_extract(payload,'$.rev') IS ?",
                                 (owner, doc, tail, row["seq"], body.get("decision"), body.get("rev")))
                conn.execute("UPDATE plan_outbox SET state='sent', sent_at=NULL, payload=? WHERE seq=?",
                             (json.dumps(target), row["seq"]))
        return view, _items(conn, owner, doc)


def _items(conn, owner, doc):
    now = time.time()
    rows = conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND "
                        "(state!='sent' OR sent_at IS NULL OR sent_at>?) ORDER BY seq", (owner, doc, now - 3))
    items = []
    for row in rows:
        body = json.loads(row["payload"])
        for field in ("text", "before", "after"):
            if isinstance(body.get(field), str):
                body[field] = mask(body[field])
        if isinstance(body.get("anchor"), dict):
            body["anchor"] = {k: body["anchor"][k] for k in ("section", "decision") if k in body["anchor"]}
        items.append({"client_id": row["client_id"], "tail": row["tail"], "state": row["state"],
                      "code": row["code"], "body": body})
    return items


def acknowledge(db, owner, doc, client_ids):
    """Start the brief Sent window only after the reader has accepted the receipt."""
    now = time.time()
    db.conn.executemany("UPDATE plan_outbox SET sent_at=? WHERE owner=? AND doc=? AND client_id=? "
                        "AND state='sent' AND sent_at IS NULL",
                        ((now, owner, doc, key) for key in client_ids))
