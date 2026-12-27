"""Ordered delivery of one account's changes to a shared Library plan."""

import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from uuid import uuid4

from brindle import airgap, bus, config, inbox_team
from brindle.db import DB
from brindle.pro.analysis_docs import FIREWALL, Refused, firewall_refused
from brindle.pro.auth import AuthError
from brindle.redact import mask, mask_data
from brindle.service.errors import ServiceError, network_error

log = logging.getLogger(__name__)
current = ContextVar("plan_outbox", default=None)
_locks = [threading.Lock() for _ in range(64)]


class ChatDeliveryDeferred(Exception):
    """Leave this chat row waiting and continue the delivery pass."""


class ChatLookupUnanswered(Exception):
    """A queued row's Library link couldn't be looked up for the moment: it and the rows after it wait."""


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
        yield client_id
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


def _last_id(view):
    """The newest thread or reply ID. The Library numbers both in one rising sequence."""
    return max((i["id"] for t in view.get("threads") or [] if isinstance(t, dict)
                for i in (t, *(t.get("replies") or [])) if isinstance(i, dict) and isinstance(i.get("id"), int)),
               default=-1)


def _matching_ids(view, owner, tail, body, *, anchored=True):
    """Matching Library thread or reply IDs, scoped to this author and, if ``anchored``, anchor."""
    matches = set()
    for thread in view.get("threads") or []:
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), int):
            continue
        if "parent" in body:
            if thread.get("id") == body["parent"]:
                matches.update(r["id"] for r in thread.get("replies") or []
                               if isinstance(r, dict) and isinstance(r.get("id"), int) and not r.get("from_supervisor")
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
                and bool(thread.get("question")) == bool(body.get("question"))
                and (not anchored or all(anchor.get(k) == v for k, v in want.items()))):
            matches.add(thread["id"])
    return matches


def _unclaimed_matches(conn, owner, doc, tail, body, view, prior_match, *, anchored=True):
    candidates = {i for i in _matching_ids(view, owner, tail, body, anchored=anchored) if i > prior_match}
    if candidates:
        assigned = conn.execute(
            "SELECT json_extract(payload,'$.thread_item') FROM plan_outbox WHERE owner=? AND doc=? "
            "AND kind='plan' AND state='sent' AND json_extract(payload,'$.parent') IS ?", (owner, doc, body.get("parent")))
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
                       "WHERE owner=? AND doc=? AND kind='plan' AND state='waiting' AND attempted=0", (owner, doc))
            refused, unconfirmed = [], []
            for row in tx.execute(
                "SELECT state,client_id,tail,json_extract(payload,'$.rev') AS rev FROM plan_outbox "
                "WHERE owner=? AND doc=? AND kind='plan' AND state IN ('refused','waiting','unconfirmed') "
                "ORDER BY seq", (owner, doc)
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
    view = _read_for_delivery(db, owner, doc, load)
    return view, _name_candidates(db.conn, owner, doc, items, view)


def _name_candidates(conn, owner, doc, items, view):
    """Add to each undelivered question the threads in ``view`` it may have been saved as
    (``maybe_threads``), so the reader doesn't show those as being answered. A thread that a sent
    question was saved as isn't one of them, even with the same words: that one was delivered."""
    for item in items:
        if item["state"] != "unconfirmed" or not item["body"].get("question") or "parent" in item["body"]:
            continue
        row = conn.execute("SELECT payload, prior_match FROM plan_outbox WHERE owner=? AND doc=? AND client_id=?",
                           (owner, doc, item["client_id"])).fetchone()
        item["body"]["maybe_threads"] = sorted(_unclaimed_matches(
            conn, owner, doc, item["tail"], mask_data(json.loads(row["payload"])), view, row["prior_match"],
            anchored=False))
    return items


DECIDED = (400, 403, 404, 409, 422)


def _held(exc, asking):
    """Whether a failed Library call leaves the change waiting, with no error for the app. A question
    waits on every failure that isn't the Library's own refusal (a cut answer, a gateway's 5xx):
    it may be saved, and told of an error the app would send it again as a new one."""
    if network_error(exc):
        return True
    return asking and (isinstance(exc, AuthError) or (
        isinstance(exc, Refused) and (exc.status not in DECIDED or exc.code == "key_unavailable")))


def saved_question(db, owner, doc, client_id):
    """The Library ID this client ID's question was saved as, once it is known."""
    row = db.conn.execute("SELECT json_extract(payload,'$.thread_item') FROM plan_outbox WHERE owner=? AND doc=? "
                          "AND client_id=? AND state='sent' AND json_extract(payload,'$.question')",
                          (owner, doc, client_id)).fetchone()
    return row[0] if row else None


def undelivered_questions(db, owner):
    """Saved questions that no supervisor has been sent: the daemon ended before, or while, sending them."""
    return db.conn.execute(
        "SELECT * FROM (SELECT seq, doc, repo, json_extract(payload,'$.thread_item') AS item, "
        "json_extract(payload,'$.visual') AS visual FROM plan_outbox "
        "WHERE owner=? AND state='sent' AND json_extract(payload,'$.question')) o WHERE NOT EXISTS ("
        "SELECT 1 FROM doc_questions q WHERE q.doc_id=o.doc AND q.thread_id=o.item AND q.owner=? AND q.state!='starting') "
        "ORDER BY seq", (owner, owner)).fetchall()


def deliver(db, owner, doc, send, load, *, org_id=None, item=None, legacy=False, observed=None):
    """Persist before sending. A read can supply evidence keyed by its unconfirmed client IDs.

    A question (``question`` in its body) is kept with the ID the Library saved it as, so its one
    delivery to the supervisor (``undelivered_questions``) never depends on which answer was lost."""
    conn = db.conn
    observed = observed or {}
    asking = False
    if item:
        client_id, tail, body, repo = item
        asking = bool(body.get("question"))
        conn.execute(
            "INSERT INTO plan_outbox(owner,doc,client_id,tail,payload,repo) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(owner,doc,client_id) DO NOTHING",
            (owner, doc, client_id, tail, json.dumps(mask_data(body)), repo),
        )
    with _locks[hash((db.path, owner, doc)) % len(_locks)]:
        view = features = None
        for row in conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND kind='plan' "
                                "AND state IN ('waiting','unconfirmed') ORDER BY seq", (owner, doc)).fetchall():
            unconfirmed = row["state"] == "unconfirmed"
            prior_read = observed.get(row["client_id"]) if unconfirmed else None
            if unconfirmed and (row["keyed"] or (view is None and prior_read is None)):
                continue
            body = mask_data(json.loads(row["payload"]))
            body.pop("request_refused_by_server", None)
            asked = {k: True for k in ("question", "visual") if body.get(k)}
            if unconfirmed and asked:
                continue        # no later read can tell which saved question is this one
            body.pop("visual", None)           # this machine's own marks: the Library has no field for a
            if "parent" in body:               # visual, nor for a question asked in a reply
                body.pop("question", None)
            if row["repo"]:
                config.load_repo_config(row["repo"])
            if airgap.enabled():
                break
            tail = row["tail"]
            if not unconfirmed and features is None and (row["attempted"] or tail in ("/comments", "/suggestions")):
                try:
                    view = _read_for_delivery(db, owner, doc, load)
                except Exception as exc:
                    if _held(exc, asking):
                        break
                    raise
                features = view.get("features") or []
            evidence = prior_read if view is None else view
            posted = reread = False
            try:
                already_saved = False
                prior_match = row["prior_match"]
                keyed = False
                if tail in ("/comments", "/suggestions"):
                    feature = "comment_idempotency" if tail == "/comments" else "suggestion_idempotency"
                    keyed = bool(row["keyed"]) if row["attempted"] else feature in features
                    if not row["attempted"]:
                        prior_match = (_last_id(evidence) if asked
                                       else max(_matching_ids(evidence, owner, tail, body), default=-1))
                    elif not keyed and asked:
                        # The limit of a Library without keys: the lost POST may have saved the question,
                        # may still save it, or may never have arrived, and the same words may be this
                        # account's from another device. So it is neither matched nor sent again: the
                        # person sees that it wasn't delivered, and can ask again.
                        conn.execute("UPDATE plan_outbox SET state='unconfirmed' WHERE seq=?", (row["seq"],))
                        continue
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
                    posted = True
                    if asked and not _matching_ids(view, owner, tail, body, anchored=False):
                        view = evidence = load()     # an answer without the threads can't name the question
                        reread = True
            except Exception as exc:
                if _held(exc, asking):
                    break
                if not isinstance(exc, Refused) or exc.status not in DECIDED:
                    raise
                reason = {403: "forbidden", 404: "forbidden", 409: "stale"}.get(exc.status, "invalid")
                state = "unconfirmed" if row["attempted"] or posted else "refused"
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
                if asked:
                    # A supervisor is sent exactly this question, so its ID must be certain. A write's
                    # answer is the design it made, so its newest match is the question. A keyed
                    # replay may have written nothing: its answer holds the question somewhere after
                    # prior_match, wherever its passage has moved since, so one match is it and
                    # several can't be told apart until the Library says which item a key saved.
                    wrote = not reread and not row["attempted"]
                    candidates = _unclaimed_matches(conn, owner, doc, tail, body, evidence, prior_match,
                                                    anchored=False)
                    if not candidates or (len(candidates) > 1 and not wrote):
                        log.warning("brindle: a question on design %s was sent but can't be told apart in the "
                                    "Library's answer, so no supervisor was asked", doc)
                        conn.execute("UPDATE plan_outbox SET state='unconfirmed' WHERE seq=?", (row["seq"],))
                        continue
                    target.update(asked, thread_item=max(candidates))
                elif tail in ("/comments", "/suggestions") and not (keyed and row["attempted"]):
                    # A keyed replay acknowledges this client ID, but its response is a whole
                    # design. An identical newer thread might have been written elsewhere.
                    candidates = _unclaimed_matches(conn, owner, doc, tail, body, evidence, prior_match)
                    if len(candidates) == 1:
                        target["thread_item"] = candidates.pop()
                if tail in ("/votes", "/sign-offs"):
                    conn.execute("UPDATE plan_outbox SET state='sent',sent_at=0,payload='{}' "
                                 "WHERE owner=? AND doc=? AND kind='plan' AND tail=? AND seq<? AND state='refused' "
                                 "AND json_extract(payload,'$.decision') IS ? AND json_extract(payload,'$.rev') IS ?",
                                 (owner, doc, tail, row["seq"], body.get("decision"), body.get("rev")))
                wait_changed = False
                requested = target.get("request_changes")
                # The feed can write to the DB while holding its lock.
                feed = inbox_team.review_row(owner, doc) if requested else None
                records_review = requested or tail == "/sign-offs"
                with (db.tx() if records_review else nullcontext(conn)) as tx:
                    if records_review:
                        from brindle import inbox_waiting

                        if requested:
                            wait_changed = inbox_waiting.remember_revision(
                                tx, owner, doc, body["rev"], evidence, org_id=org_id,
                                thread_id=target.get("thread_item"), feed=feed or {}, now=time.time())
                        else:
                            wait_changed = inbox_waiting.confirm_signoff(
                                tx, owner, doc, body["rev"], evidence, org_id=org_id)
                    tx.execute("UPDATE plan_outbox SET state='sent', sent_at=NULL, payload=? WHERE seq=?",
                               (json.dumps(target), row["seq"]))
                if wait_changed:
                    bus.publish(db, inbox_team.CHANGED)
                if tail == "/sign-offs":
                    bus.publish(db, "visual.plan_changed", doc_id=doc)
        items = _items(conn, owner, doc)
        return view, items if view is None else _name_candidates(conn, owner, doc, items, view)


def _items(conn, owner, doc):
    now = time.time()
    rows = conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND kind='plan' AND "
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
                        "AND kind='plan' AND state='sent' AND sent_at IS NULL",
                        ((now, owner, doc, key) for key in client_ids))


# -- Team chat's kinds (docs/design/team-chat/spec.md, 5.5) ----------------------------------------
#
# A chat row is one more kind of item in this table: its doc is ``<org>/<conv>`` (``<org>/s/<root>``
# for a session), its tail the server path below the conversation, its client_id the idempotency
# key. Nothing above reads a row whose kind is not 'plan', and nothing below reads a plan row.

# The WHERE term of the ``plan_outbox_pending`` partial index (db.py): a query reads only unsent rows, not
# the delivered receipts kept beside them, when it repeats this term as written.
_PENDING = "state!='sent'"

BUSY_WAIT = 1.0     # seconds a chat_busy waits: the server names it only in a header the client doesn't expose (1)


def _named_refusal(exc):
    """The server's named refusal code, or None when the answer doesn't identify the row's error."""
    status, code = getattr(exc, "status", None), getattr(exc, "code", None)
    if not isinstance(status, int) or not 400 <= status < 500 or status in (401, 408):
        return None
    named = code if isinstance(code, str) and code else None
    if named == "chat_busy":
        return named
    if status == 429:
        return None
    return named


PLAN_OFFER_STOP_CODES = frozenset({"taken", "not_approved", "claimed", "shipped", "not_found"})


def _plan_offer_accept(body):
    return body.get("offer") == "plan" and body.get("action") == "accept"


def stopped_plan_offer(row):
    return bool(row and _plan_offer_accept(row["body"]) and row["code"] in PLAN_OFFER_STOP_CODES)


def chat_rows(db, owner, doc):
    """The doc's chat rows still to show the person (waiting or refused), in order."""
    rows = db.conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND kind!='plan' "
                           f"AND {_PENDING} AND state IN ('waiting','refused') ORDER BY seq", (owner, doc)).fetchall()
    return [{"seq": r["seq"], "kind": r["kind"], "client_id": r["client_id"], "tail": r["tail"], "state": r["state"],
             "code": r["code"], "body": json.loads(r["payload"])} for r in rows]


def recent_sent_messages(db, owner, doc, since):
    """Recently accepted messages still waiting for their server event to enter the local cache."""
    rows = db.conn.execute(
        "SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND kind='chat' AND tail='/messages' "
        "AND state='sent' AND sent_at>=? AND json_extract(payload,'$.text') IS NOT NULL ORDER BY seq",
        (owner, doc, since)).fetchall()
    return [{"seq": r["seq"], "kind": r["kind"], "client_id": r["client_id"], "tail": r["tail"], "state": "waiting",
             "code": None, "body": json.loads(r["payload"])} for r in rows]


def clear_cached_messages(conn, owner, doc, client_ids):
    """Drop temporary display fields once the accepted message is present in the page cache."""
    if not client_ids:
        return
    marks = ",".join("?" * len(client_ids))
    conn.execute(
        "UPDATE plan_outbox SET payload=CASE WHEN json_extract(payload,'$.notices') IS NULL THEN '{}' "
        "ELSE json_object('notices',json_extract(payload,'$.notices')) END "
        f"WHERE owner=? AND doc=? AND kind='chat' AND tail='/messages' AND state='sent' AND client_id IN ({marks}) "
        "AND json_extract(payload,'$.text') IS NOT NULL", (owner, doc, *client_ids))


def queue_chat(db, owner, doc, item, *, kind="chat", launch=None):
    """``item`` (``client_id``, ``tail``, ``body``) written to the outbox and nothing sent: a local
    route answers at once and the chat link sends it (``deliver_chat``). One row per idempotency
    key, so a double click is one row. Whether a row was written."""
    client_id, tail, body = item
    return db.conn.execute("INSERT INTO plan_outbox(owner,doc,client_id,tail,payload,kind,launch) VALUES(?,?,?,?,?,?,?) "
                           "ON CONFLICT(owner,doc,client_id) DO NOTHING",
                           (owner, doc, client_id, tail, json.dumps(mask_data(body)), kind,
                            json.dumps(launch) if launch else None)).rowcount > 0


def chat_row(db, owner, prefix, client_id, *, unique=False):
    """The chat row with ``client_id`` among the docs under ``prefix`` (``<org>/``), or None."""
    rows = db.conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND kind!='plan' AND client_id=? "
                           "AND substr(doc, 1, ?)=? ORDER BY seq DESC LIMIT ?",
                           (owner, client_id, len(prefix), prefix, 2 if unique else 1)).fetchall()
    if len(rows) > 1:
        raise ServiceError("conflict", "name the conversation for this key", 409)
    return _chat_row(rows[0]) if rows else None


def chat_row_in_doc(db, owner, doc, client_id):
    """Read the same key queue_chat inserts, even if another conversation reused the client id."""
    row = db.conn.execute("SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND client_id=? AND kind!='plan'",
                          (owner, doc, client_id)).fetchone()
    return _chat_row(row)


def _chat_row(row):
    if row is None:
        return None
    return {"seq": row["seq"], "doc": row["doc"], "kind": row["kind"], "client_id": row["client_id"], "tail": row["tail"],
            "state": row["state"], "code": row["code"], "body": json.loads(row["payload"])}


def unsent_removed(db, owner):
    """This account's refused messages, edits and work requests in conversations it can no longer open:
    :func:`refuse_chat` keeps them to copy or discard, and no conversation is left to list them."""
    rows = db.conn.execute(
        "SELECT * FROM plan_outbox o WHERE owner=? AND state='refused' AND kind IN ('chat','request') "
        f"AND {_PENDING} AND NOT EXISTS(SELECT 1 FROM chat_convs c WHERE c.org||'/'||c.conv=o.doc) ORDER BY seq",
        (owner,)).fetchall()
    return [row for row in map(_chat_row, rows) if unsent_text(row) is not None]


def unsent_text(row):
    """The words of a chat row the person wrote, or None for any other row (a delete, a mute, an act)."""
    body = row["body"]
    if row["kind"] == "request" and row["tail"] == "/requests":
        return "\n\n".join(str(body[k]) for k in ("title", "text") if body.get(k))
    if row["kind"] == "chat" and re.fullmatch(r"/messages(/[1-9][0-9]*)?", row["tail"]) and not body.get("delete"):
        return str(body.get("text") or "")
    return None


def chat_notices(db, owner, doc, client_ids):
    """The notices the server answered to each sent message of ``client_ids`` that had any (card c2)."""
    if not client_ids:
        return {}
    marks = ",".join("?" * len(client_ids))
    rows = db.conn.execute(f"SELECT client_id, payload FROM plan_outbox WHERE owner=? AND doc=? AND kind='chat' "
                           f"AND state='sent' AND tail='/messages' AND client_id IN ({marks})",
                           (owner, doc, *client_ids)).fetchall()
    found = {r["client_id"]: json.loads(r["payload"] or "{}").get("notices") for r in rows}
    return {k: v for k, v in found.items() if isinstance(v, list) and v}


def discard_chat(db, owner, doc, client_id, *, match=None):
    """The person discards a refused row: it is never sent. Whether one was removed."""
    sql = ("DELETE FROM plan_outbox WHERE owner=? AND doc=? AND client_id=? AND kind!='plan' AND state='refused'")
    args = (owner, doc, client_id)
    if match is not None:
        sql += " AND seq=? AND kind=? AND tail=?"
        args += (match["seq"], match["kind"], match["tail"])
    return db.conn.execute(sql, args).rowcount > 0


_ACT_TAIL = re.compile(r"/requests/([^/]+)/act|/act/([^/]+)")


def _act_tails(request):
    """The outbox tails of an act on a work request: the person's answer, and an agent's act."""
    return (f"/requests/{request}/act", f"/act/{request}")


def refused_act(db, owner, doc, request):
    """The latest of this account's acts on ``request`` that the server refused, or None."""
    return _chat_row(db.conn.execute(
        "SELECT * FROM plan_outbox WHERE owner=? AND doc=? AND kind='request' AND state='refused' "
        "AND tail IN (?,?) ORDER BY seq DESC LIMIT 1", (owner, doc, *_act_tails(request))).fetchone())


def clear_stopped_plan_offer(db, owner, row):
    """Clear the receipt we observed without clearing a newer refusal for the same offer."""
    return db.conn.execute(
        "DELETE FROM plan_outbox WHERE owner=? AND doc=? AND client_id=? AND state='refused' "
        "AND json_extract(payload, '$.offer')='plan' AND json_extract(payload, '$.action')='accept' "
        "AND json_extract(payload, '$.offer_attempt') IS ?",
        (owner, row["doc"], row["client_id"], row["body"].get("offer_attempt")),
    ).rowcount == 1


def discard_refused_acts(db, owner, doc, request):
    """A new act on ``request`` replaces the refused ones, whose fixed keys would otherwise keep it
    from being queued. A row still waiting is never touched."""
    db.conn.execute("DELETE FROM plan_outbox WHERE owner=? AND doc=? AND kind='request' AND state='refused' "
                    "AND tail IN (?,?)", (owner, doc, *_act_tails(request)))


def _refused_files(db, owner, doc, client_id):
    """The refused ``file`` rows the refused row ``client_id`` names, as ``(client_id, path)``."""
    row = db.conn.execute("SELECT payload FROM plan_outbox WHERE owner=? AND doc=? AND client_id=? AND kind!='plan' "
                          "AND state='refused'", (owner, doc, client_id)).fetchone()
    named = json.loads(row["payload"]).get("files") if row else None
    if not isinstance(named, list) or not named:
        return []
    marks = ",".join("?" * len(named))
    rows = db.conn.execute(f"SELECT client_id, payload FROM plan_outbox WHERE owner=? AND doc=? AND kind='file' "
                           f"AND state='refused' AND client_id IN ({marks})", (owner, doc, *map(str, named)))
    return [(r["client_id"], str(json.loads(r["payload"]).get("path") or "")) for r in rows]


def missing_files(db, owner, doc, client_id):
    """The refused files the refused message ``client_id`` names whose copy is gone from this machine:
    they cannot be sent again, so the message cannot either until the person attaches them anew."""
    return [f for f, path in _refused_files(db, owner, doc, client_id) if not (path and os.path.isfile(path))]


def resend_chat(db, owner, doc, client_id):
    """The person sends a refused row again: it waits its turn, with the same key. A message's refused
    files wait with it, since a refused file refuses the message that names it again at once. All in
    one write transaction: the message is claimed first (a discarded one is not there to claim), and its
    files move only while it is the claimed parent, so no file is uploaded for a message that is gone.
    ``"moved"``; ``"missing"`` when a file's copy is gone (nothing moves: the person attaches it anew);
    ``"none"`` when no such refused row."""
    conn = db.conn
    with nullcontext() if conn.in_transaction else db.tx():
        gone = missing_files(db, owner, doc, client_id)
        if gone:
            outcome = "missing"
        else:
            files = [f for f, _ in _refused_files(db, owner, doc, client_id)]
            claimed = conn.execute("UPDATE plan_outbox SET state='waiting', code=NULL, attempted=0, "
                                   "payload=CASE WHEN kind='request' AND tail='/requests' "
                                   "THEN json_remove(payload, '$.request_refused_by_server') ELSE payload END "
                                   "WHERE owner=? AND doc=? AND "
                                   "client_id=? AND kind!='plan' AND state='refused'",
                                   (owner, doc, client_id)).rowcount > 0
            if claimed and files:
                conn.execute(f"UPDATE plan_outbox SET state='waiting', code=NULL WHERE owner=? AND doc=? AND "
                             f"kind='file' AND state='refused' AND client_id IN ({','.join('?' * len(files))}) "
                             "AND EXISTS(SELECT 1 FROM plan_outbox WHERE owner=? AND doc=? AND client_id=? "
                             "AND kind!='plan' AND state='waiting')", (owner, doc, *files, owner, doc, client_id))
            outcome = "moved" if claimed else "none"
    return outcome


def confirmed_launches(db, owner, doc):
    """Local choices survive acknowledgement until the session or its failure is recorded."""
    rows = db.conn.execute("SELECT launch FROM plan_outbox WHERE owner=? AND doc=? AND kind='request' "
                           "AND state='sent' AND launch IS NOT NULL ORDER BY seq", (owner, doc))
    return [json.loads(row["launch"])["request"] for row in rows]


# A staged ``file`` row (alias ``o``) leaves only once a waiting message of its doc names it: until then
# (the person still types, their post failed, or a later file of the same attachment was refused) its
# bytes stay on this machine and no delivery pass is owed for it.
_STAGED = ("(o.kind='file' AND NOT EXISTS(SELECT 1 FROM plan_outbox m, "
           "json_each(CASE WHEN json_valid(m.payload) THEN m.payload END, '$.files') f "
           "WHERE m.owner=o.owner AND m.doc=o.doc AND m.state!='sent' AND m.kind NOT IN ('plan','file') "
           "AND m.state='waiting' "
           "AND f.value=o.client_id))")


def sweep_abandoned_files(conn, prefix, before):
    """Inside the caller's transaction: the waiting or refused ``file`` rows under ``prefix`` (``<org>/``)
    that no waiting or refused message names (staged for a post never sent, or left by a discarded
    message) and that were staged before ``before`` (dated by their copy, written as they were staged).
    A row whose copy is gone can never be sent, so it goes whatever its age. A row goes only once its
    copy is confirmed absent: its copy is removed first (one the file cache also holds stays), and a
    filesystem error keeps the row for the next sweep. Should the transaction then roll back, the row
    is left without its copy and the next sweep drops it. How many rows were removed."""
    rows = conn.execute(
        "SELECT seq, payload FROM plan_outbox o WHERE kind='file' AND state IN ('waiting','refused') "
        "AND substr(doc, 1, ?)=? AND NOT EXISTS(SELECT 1 FROM plan_outbox m, "
        "json_each(CASE WHEN json_valid(m.payload) THEN m.payload END, '$.files') f "
        "WHERE m.owner=o.owner AND m.doc=o.doc AND m.kind NOT IN ('plan','file') "
        "AND m.state!='sent' AND m.state IN ('waiting','refused') AND f.value=o.client_id)",
        (len(prefix), prefix)).fetchall()
    removed = 0
    for row in rows:
        path = str(json.loads(row["payload"]).get("path") or "")
        try:
            staged = os.stat(path).st_mtime if path else None
        except FileNotFoundError:
            staged = None
        except OSError:         # unknown, not gone: kept for the next sweep
            continue
        if staged is not None:
            if staged >= before:
                continue
            held = conn.execute("SELECT 1 FROM chat_files WHERE path=?",
                                (path,)).fetchone()  # spelling-ok: send_file stores this row's own path string
            if not held:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError:     # the copy is still there: the row keeps tracking it
                    continue
        removed += conn.execute("DELETE FROM plan_outbox WHERE seq=?", (row["seq"],)).rowcount
    return removed


def prune_sent(conn, prefix, before, *, display_before=None):
    """Inside the caller's transaction: the sent rows under ``prefix`` (``<org>/``) delivered before
    ``before`` that nothing reads again, so every delivery pass does not walk the doc's whole history.
    Temporary message display fields older than ``display_before`` are cleared first. Then these are
    automatic session updates (a fresh key each, nothing kept), chat rows whose receipt kept nothing,
    and files that no waiting or refused message still names. Kept: a notice, a mute receipt, a launch,
    a decision or request (their keys are fixed, so the row is their idempotency), a log delete (the
    session's deletion confirmation) and anything not yet sent. How many rows were removed."""
    if display_before is not None:
        conn.execute(
            "UPDATE plan_outbox SET payload=CASE WHEN json_extract(payload,'$.notices') IS NULL THEN '{}' "
            "ELSE json_object('notices',json_extract(payload,'$.notices')) END "
            "WHERE state='sent' AND kind='chat' AND tail='/messages' AND sent_at>0 AND sent_at<? "
            "AND json_extract(payload,'$.text') IS NOT NULL AND substr(doc, 1, ?)=?",
            (display_before, len(prefix), prefix))
    return conn.execute(
        "DELETE FROM plan_outbox AS o WHERE state='sent' AND launch IS NULL AND sent_at>0 AND sent_at<? "
        f"AND substr(doc, 1, ?)=? AND (({_AUTOMATIC}) OR (kind='chat' AND payload='{{}}') "
        "OR (kind='file' AND NOT EXISTS(SELECT 1 FROM plan_outbox m, "
        "json_each(CASE WHEN json_valid(m.payload) THEN m.payload END, '$.files') f "
        "WHERE m.owner=o.owner AND m.doc=o.doc AND m.kind NOT IN ('plan','file') "
        "AND m.state!='sent' AND m.state IN ('waiting','refused') AND f.value=o.client_id)))",
        (before, len(prefix), prefix)).rowcount


def chat_docs_waiting(db, owner, prefix):
    """The docs under ``prefix`` (``<org>/``) with a waiting chat row, oldest first; a staged file
    that no waiting message names yet does not count."""
    # Two reads, one per partial index (db.py), so neither walks the owner's delivered receipts.
    rows = db.conn.execute("SELECT doc FROM ("
                           f"SELECT doc, seq FROM plan_outbox o WHERE owner=? AND {_PENDING} AND state='waiting' "
                           f"AND kind!='plan' AND NOT {_STAGED} AND substr(doc, 1, ?)=? "
                           "UNION ALL SELECT doc, seq FROM plan_outbox WHERE owner=? AND launch IS NOT NULL "
                           "AND state='sent' AND kind!='plan' AND substr(doc, 1, ?)=?"
                           ") GROUP BY doc ORDER BY min(seq)",
                           (owner, len(prefix), prefix, owner, len(prefix), prefix)).fetchall()
    return [r["doc"] for r in rows]


# Automatic updates have no draft to recover. Keep the refusal receipt without its contents.
_AUTOMATIC = "kind='session' AND tail IN ('/status','/log')"
_REFUSE = f"UPDATE plan_outbox SET state='refused', payload=CASE WHEN {_AUTOMATIC} THEN '{{}}' ELSE payload END"


def refuse_chat(conn, doc_or_prefix, *, prefix=False):
    """A conversation (or an organization) is gone: its waiting chat rows become refused,
    ``forbidden``, and are kept for the person to copy or discard; they are never sent. Except the
    delete of a private session's uploaded log: it is owed to the server whatever happens to the cache,
    so it keeps waiting for its account's next sign-in."""
    where = "substr(doc, 1, ?)=?" if prefix else "doc=?"
    args = (len(doc_or_prefix), doc_or_prefix) if prefix else (doc_or_prefix,)
    conn.execute(f"{_REFUSE}, code=CASE WHEN state='waiting' THEN 'forbidden' ELSE code END "
                 f"WHERE kind!='plan' AND {where} AND ("
                 "  (state='waiting' AND NOT (kind='session' AND tail='/log/delete')) "
                 f"  OR (state='refused' AND {_AUTOMATIC} AND payload!='{{}}'))", args)


def chat_delivery_lock(db, owner, doc):
    """Serialize a direct server mutation with delivery of this account's queued rows."""
    return _locks[hash((db.path, owner, doc)) % len(_locks)]


def _reset_unnamed_4xx_count(conn, row):
    if row["kind"] == "chat" and row["tail"] == "/messages" and row["attempted"]:
        conn.execute("UPDATE plan_outbox SET attempted=0 WHERE seq=? AND state='waiting'", (row["seq"],))


def deliver_chat(db, owner, doc, send, *, item=None, kind="chat", only=None, wait=True, resolve_library=None):
    """Persist before sending, then send the doc's waiting chat rows in order, one at a time.

    ``item`` is ``(client_id, tail, body)``, written first (one row per idempotency key: a double
    click is one row). ``send(tail, body)`` makes the server call; each body carries its row's
    client_id as ``idempotency_key``, so a row whose first send was cut off is simply sent again and
    the server answers with the first result. A network error, a server error or a 429 stops the
    pass and leaves the rows waiting; a named 4xx marks its row refused and the pass goes on, except
    ``chat_busy``, which stops the pass. An unnamed 4xx keeps that message stream waiting and lets
    other streams continue; after sixty consecutive such answers, the message is refused and its
    stream continues in order.
    Returns
    ``{"rows": chat_rows(...), "busy": seconds to wait before the next pass, or None}``.
    ``ChatDeliveryDeferred`` keeps just that row waiting and the pass goes on.
    With ``only`` (an observed outbox row), send just that row if it is at the head and the lock is free;
    return None when delivery is left to the background sender. ``wait=False`` also leaves a busy queue
    to the background sender. Only that sender resolves pasted Library links before posting them."""
    conn = db.conn
    if item:
        queue_chat(db, owner, doc, item, kind=kind)
    busy = None
    lock = chat_delivery_lock(db, owner, doc)
    if not lock.acquire(blocking=wait and only is None):
        return None
    try:
        limit = " LIMIT 1" if only is not None else ""
        waiting = conn.execute("SELECT * FROM plan_outbox o WHERE owner=? AND doc=? AND kind!='plan' "
                               f"AND {_PENDING} AND state='waiting' AND NOT {_STAGED} ORDER BY seq{limit}",
                               (owner, doc)).fetchall()
        if only is not None and (not waiting or any(waiting[0][k] != only[k] for k in ("seq", "client_id", "kind", "tail"))):
            return None
        # Only the files these rows name, read by key: not the doc's whole delivered history.
        named_files = (json.loads(r["payload"]).get("files") for r in waiting)
        wanted = sorted({str(f) for named in named_files if isinstance(named, list) for f in named})
        files = {r["client_id"]: (r["state"], json.loads(r["payload"]).get("id")) for r in conn.execute(
            "SELECT client_id,state,payload FROM plan_outbox WHERE owner=? AND doc=? AND kind='file' "
            "AND state IN ('sent','refused') AND client_id IN (SELECT value FROM json_each(?))",
            (owner, doc, json.dumps(wanted)))} if wanted else {}
        blocked_streams = set()
        for row in waiting:
            if airgap.enabled():
                break
            body = mask_data(json.loads(row["payload"]))
            stream = ((row["tail"], body.get("root") or 0)
                      if row["kind"] == "chat" and row["tail"] == "/messages" else None)
            if stream is not None and stream in blocked_streams:
                continue
            named = body.get("files") if isinstance(body.get("files"), list) else []
            if any(files.get(f, ("", None))[0] == "refused" for f in named):
                # A file is sent before the message that names it; a refused file refuses the message.
                conn.execute(f"{_REFUSE}, code='file_refused' WHERE seq=? "
                             "AND client_id=? AND state='waiting'", (row["seq"], row["client_id"]))
                continue
            if named:
                body["files"] = [files[f][1] if f in files and files[f][1] else f for f in named]
            body["idempotency_key"] = row["client_id"]
            # An earlier send can outlive access to the conversation. Recheck the
            # snapshot without keeping a read transaction open during transport.
            current = conn.execute(
                "SELECT 1 FROM plan_outbox o WHERE seq=? AND owner=? AND doc=? AND client_id=? "
                f"AND kind=? AND tail=? AND payload=? AND launch IS ? AND state='waiting' AND NOT {_STAGED}",
                (row["seq"], owner, doc, row["client_id"], row["kind"], row["tail"], row["payload"], row["launch"]),
            ).fetchone()
            if current is None:
                continue
            if body.pop("resolve_library", False):
                if resolve_library is None:
                    break
                try:
                    library = resolve_library(body["text"])
                except ChatLookupUnanswered:
                    break       # unsaved and first in line: the next pass looks it up again
                stored = json.loads(row["payload"])
                stored.pop("resolve_library", None)
                if library:
                    stored["library"] = body["library"] = library
                # Freeze even a plain-text result before POST. The same idempotency key must carry the
                # same payload after a lost reply, even if the Library gives a different answer by then.
                if not conn.execute("UPDATE plan_outbox SET payload=? WHERE seq=? AND state='waiting' AND payload=?",
                                    (json.dumps(stored), row["seq"], row["payload"])).rowcount:
                    continue
            request_create = row["kind"] == "request" and row["tail"] == "/requests"
            # Conversation removal can locally refuse the row while its POST
            # is in flight. A definitive server result supersedes that refusal.
            receipt_states = ("(state='waiting' OR (state='refused' AND code='forbidden'))"
                              if request_create else "state='waiting'")
            try:
                reply = send(row["tail"], body) or {}
            except ChatDeliveryDeferred:
                _reset_unnamed_4xx_count(conn, row)
                continue
            except Exception as exc:
                code = _named_refusal(exc)
                plan_accept = _plan_offer_accept(body)
                if code is None:
                    status = getattr(exc, "status", None)
                    if network_error(exc):
                        _reset_unnamed_4xx_count(conn, row)
                        break
                    if isinstance(status, int):
                        if status in (401, 408, 429):
                            _reset_unnamed_4xx_count(conn, row)
                            break
                        if 400 <= status < 500:
                            if row["kind"] == "chat" and row["tail"] == "/messages":
                                count = int(row["attempted"] or 0)
                                if not 0 <= count < 60:
                                    count = 0
                                if count + 1 >= 60:
                                    conn.execute(f"{_REFUSE}, code='unconfirmed', attempted=60 WHERE seq=? "
                                                 "AND client_id=? AND state='waiting'",
                                                 (row["seq"], row["client_id"]))
                                    continue
                                conn.execute("UPDATE plan_outbox SET attempted=? WHERE seq=? AND state='waiting'",
                                             (count + 1, row["seq"]))
                                blocked_streams.add(stream)
                            continue
                        _reset_unnamed_4xx_count(conn, row)
                        break
                    # This row stays at the head of its conversation's queue. The type alone: an
                    # exception's text can quote the message or a token.
                    _reset_unnamed_4xx_count(conn, row)
                    log.warning("brindle: a Team chat %s row couldn't be sent (%s); the rows after it wait",
                                row["kind"], type(exc).__name__)
                    raise
                if code == "chat_busy":
                    _reset_unnamed_4xx_count(conn, row)
                    busy = BUSY_WAIT
                    break
                refused = ("UPDATE plan_outbox SET state='refused',"
                           " payload=json_set(payload, '$.request_refused_by_server', json('true'))"
                           if request_create else _REFUSE)
                conn.execute(f"{refused}, code=? WHERE seq=? AND client_id=? "
                             f"AND {receipt_states}", (code, row["seq"], row["client_id"]))
                if (plan_accept and getattr(exc, "status", None) == 409
                        and code not in PLAN_OFFER_STOP_CODES and code not in ("conflict", "request_settled")):
                    reply = getattr(exc, "reply", None)
                    description = reply.get("error_description") if isinstance(reply, dict) else None
                    if isinstance(description, str) and description.strip():
                        conn.execute("UPDATE plan_outbox SET payload=json_set(payload, '$.refused_detail', ?) "
                                     "WHERE seq=? AND state='refused'", (mask(description.strip())[:1000], row["seq"]))
                if plan_accept and code in ("taken", "claimed"):
                    reply = getattr(exc, "reply", None)
                    holder = reply.get("holder") if isinstance(reply, dict) else None
                    if isinstance(holder, dict) and isinstance(holder.get("id"), str):
                        name = holder.get("name")
                        conn.execute("UPDATE plan_outbox SET payload=json_set(payload, '$.holder', json(?)) WHERE seq=?",
                                     (json.dumps({"id": holder["id"], "name": name if isinstance(name, str) else None}), row["seq"]))
                if row["kind"] == "request" and (act := _ACT_TAIL.fullmatch(row["tail"])):
                    # The server has no event for an act it refused: an open card reads it again from this.
                    org, _, conv = doc.partition("/")
                    bus.publish(db, "chat.changed", org=org, what="request", request=act[1] or act[2], conv=conv)
                    if plan_accept and code in PLAN_OFFER_STOP_CODES:
                        from brindle import inbox_team

                        bus.publish(db, inbox_team.CHANGED)
                if row["kind"] == "file":
                    files[row["client_id"]] = ("refused", None)
                continue
            if row["tail"] == "/messages" and named:
                from brindle import chat_cache

                org, _, conv = doc.partition("/")
                root = int(body.get("root") or 0)
                seq = (reply.get("thread_seq") if root else None) or reply.get("seq")
                if conv and isinstance(seq, int) and seq > 0:
                    chat_cache.bind_uploads(db, org, conv, root, seq, body["files"])
            # Keep only the receipt data needed after acceptance, plus a short-lived page copy of a
            # message until its event reaches the cache.
            kept = {"id": reply["id"]} if row["kind"] == "file" and isinstance(reply.get("id"), str) else {}
            if row["tail"] == "/prefs" and "muted" in body:
                # A bootstrap spanning this delivery must preserve the local mute. Keep only
                # the fact that the row changed it, so follow-only receipts do not count.
                kept = {"mute_changed": True}
            if kept and body.get("masked"):
                kept |= {"masked": True, "name": body.get("name")}
            if row["kind"] == "chat" and row["tail"] == "/messages":
                kept.update({key: body[key] for key in ("text", "root") if key in body})
                if isinstance(reply.get("notices"), list) and reply["notices"]:
                    kept["notices"] = reply["notices"]
            view = reply.get("request") or {}
            launch = row["launch"]
            if launch:
                # Distinguish a consumed intent from an old receipt that never stored local choices.
                kept = {"launch_recorded": True}
                if (view.get("state") != "working" or view.get("request") != json.loads(launch)["request"]
                        or view.get("conv") != doc.partition("/")[2] or (view.get("to") or {}).get("sub") != owner):
                    launch = None
            decision = None
            if row["kind"] == "request" and (act := _ACT_TAIL.fullmatch(row["tail"])):
                request = act[1] or act[2]
                decision = {f"act-accept-{request}": "accepted", f"act-reject-{request}": "rejected",
                            f"act-delete-{request}": "deleted"}.get(row["client_id"])
                if decision:
                    # The feed and exchange share the server clock. A receipt can arrive well after the act.
                    for entry in reversed(view.get("exchange") or []):
                        if (entry.get("type") == decision and (entry.get("by") or {}).get("sub") == owner
                                and type(entry.get("at")) in (int, float)):
                            kept["acted_at"] = entry["at"]
                            break
            saved = conn.execute("UPDATE plan_outbox SET state='sent', code=NULL, sent_at=?, payload=?, launch=?, attempted=0 "
                                 f"WHERE seq=? AND client_id=? AND {receipt_states}",
                                 (time.time(), json.dumps(kept), launch, row["seq"], row["client_id"]))
            if saved.rowcount and decision and (not row["launch"] or launch):
                from brindle import inbox_team

                bus.publish(db, inbox_team.CHANGED)
            if row["kind"] == "chat" and body.get("delete") and row["tail"].startswith("/messages/"):
                from brindle import inbox_team

                org, _, conv = doc.partition("/")
                target = row["tail"].removeprefix("/messages/")
                if conv and target.isdecimal():
                    inbox_team.forget_message(db, owner, org, conv, int(body.get("root") or 0), int(target))
            if row["kind"] == "file":
                files[row["client_id"]] = ("sent", kept.get("id"))
    finally:
        lock.release()
    return {"rows": chat_rows(db, owner, doc), "busy": busy}
