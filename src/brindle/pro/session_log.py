"""Supervisor sessions in Team chat: status, log and the permission events
(docs/design/team-chat/spec.md, sections 5.11 and 5.13). Card s2 builds the uploader; card a3 adds
the request and preset fields of the status body and the preset check, in a function of its own.

Every write goes through the outbox (kind ``session``, doc ``<org>/s/<root_id>``), in order per session:
``/status`` rows carry a status body, ``/log`` rows a batch of masked events. A log row's ``first`` is
set when it is sent, from ``chat_log_heads`` (the server's head as it last answered), so a
refused row never leaves a gap that would stop every later batch. ``send_row`` is the outbox's sender
for these rows; the chat link runs it.

Whether a session is offered is decided in one place. The uploader makes the full check each tick
(``_context``: not shell, not private, not scratch, a repository address, a channel linked to it that the person is
in, not started while chat was off) and records the channel in the session's row; ``offered`` reads that
row and the cache, and answers "not offered" whenever it cannot tell.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

from brindle import bus, chat_cache, filelock, knowledge, plan_outbox
from brindle.db import DB, Agent
from brindle.redact import mask_data

RENEW_SECONDS = 60          # a running session's status is renewed this often (section 5.11)
LOG_BATCH = 500             # events in one log append (the server's limit)
TAG = re.compile(r"^[a-z0-9][a-z0-9-]{0,15}$")     # the server's tag pattern
STATES = ("working", "waiting_owner", "idle")
PERMISSION_STATES = ("answered", "expired")

log = logging.getLogger(__name__)

# Called with a root id after a row is queued, so the running chat link sends it now (set by the link).
on_queued: Callable[[str], None] | None = None
_locks = [threading.Lock() for _ in range(16)]


def _stripe(root_id: str) -> int:
    """The session's lock stripe: the same in every process (``hash`` of a string is salted per process)."""
    return int.from_bytes(hashlib.sha256(root_id.encode()).digest()[:4], "big") % len(_locks)


def _lock(root_id: str) -> threading.Lock:
    return _locks[_stripe(root_id)]


def _switch_file(db: DB, stripe: int) -> str | None:
    """The lock file of a stripe's privacy switches, beside the database every process of this machine
    shares; None for a database in memory, which no other process can open."""
    if not db.path or db.path == ":memory:":
        return None
    return f"{os.path.realpath(db.path)}.privacy-{stripe}.lock"


@contextmanager
def privacy_locks(db: DB, root_ids: set[str] | list[str]) -> Iterator[None]:
    """Hold the privacy switch of every session in ``root_ids``, in this process and every other one on
    the machine (the detached ``brindle _learn-rules`` helper, the CLI, the daemon): ``set_private`` commits
    only while it holds the same locks, so a caller that reads privacy under them and dispatches before
    letting go never sends what a switch made private in between. The locks are taken in one order
    (stripe, then the thread locks before the stripe's file lock), the order ``set_private`` takes its one
    stripe in, so two holders cannot wait on each other. Hold no database transaction under them while
    waiting: ``set_private`` opens one after taking them."""
    by_stripe: dict[int, list[str]] = {}
    for root_id in root_ids:
        by_stripe.setdefault(_stripe(root_id), []).append(root_id)
    with ExitStack() as stack:
        for stripe in sorted(by_stripe):
            taken: set[int] = set()
            for root_id in sorted(by_stripe[stripe]):
                lock = _lock(root_id)
                if id(lock) not in taken:
                    taken.add(id(lock))
                    stack.enter_context(lock)
            path = _switch_file(db, stripe)
            if path is not None:
                stack.enter_context(filelock.locked(path))
        yield


# How many times each session's privacy was switched, either way (bumped under the session's lock). A status
# body built before a switch is stale after it, even if the session is offered to the same place again.
_switches: dict[str, int] = {}


# -- the session's row ------------------------------------------------------------------------------


def row(db: DB, root_id: str) -> dict[str, Any] | None:
    found = db.conn.execute("SELECT * FROM chat_sessions WHERE root_id=?", (root_id,)).fetchone()
    if found is None:
        return None
    out = dict(found)
    try:
        sent = json.loads(out.get("sent") or "{}")
    except ValueError:
        sent = {}
    out["sent"] = sent if isinstance(sent, dict) else {}
    return out


def _save(c: sqlite3.Connection, root_id: str, **fields: Any) -> None:
    fields = {k: (json.dumps(v) if k == "sent" else v) for k, v in fields.items()}
    c.execute("INSERT INTO chat_sessions (root_id) VALUES (?) ON CONFLICT (root_id) DO NOTHING", (root_id,))
    if fields:
        c.execute(f"UPDATE chat_sessions SET {', '.join(f'{k}=?' for k in fields)} WHERE root_id=?",
                  (*fields.values(), root_id))


def doc(org: str, root_id: str) -> str:
    """The outbox doc of a session's rows."""
    return f"{org}/s/{root_id}"


def _owner(db: DB, org: str) -> str | None:
    me = chat_cache.person(db, org, "me")
    sub = me.get("sub") if isinstance(me, dict) else None
    return str(sub) if sub else None


# (org, owner, owner token, activation): one account's Team chat, from when it came on until it goes off or
# another account signs in. The same account back after either is another one.
Account = tuple[str, str, "str | None", Any]


def _account(db: DB, org: str) -> Account | None:
    """Whose Team chat ``org``'s cache is now, or None when no one is signed in."""
    with db.snapshot():
        owner = _owner(db, org)
        return (org, owner, chat_cache.owner_token(db, org), chat_cache.person(db, org, "on_since")) if owner else None


def _stands(db: DB, account: Account | None) -> bool:
    """Whether what was decided for ``account`` still holds (None: the caller decided for no account)."""
    return account is None or _account(db, account[0]) == account


def _is_shell(root: Agent | None) -> bool:
    return root is not None and root.provider == "shell"


def _offer(db: DB, root_id: str, *, finishing: bool = False) -> tuple[dict[str, Any], str] | None:
    """The standing offer and owner. Only a finish may close an offer after its link is removed."""
    found = row(db, root_id)
    if found is None or found["private"] or not found["org"] or not found["conv"]:
        return None
    root = db.get_agent(root_id)
    if _is_shell(root):
        return None
    owner = _owner(db, found["org"])
    if owner is None or _delete_refused(db, found["org"], root_id, owner):
        return None
    if not finishing:
        ws = db.get_workspace(root.workspace_id) if root else None
        address = chat_cache.repo_address(ws.repo_root) if ws else None
        if found["conv"] not in chat_cache.linked_channels(db, found["org"], address):
            return None
    return found, owner


def offered_channel(db: DB, root_id: str) -> tuple[str, str] | None:
    """The recorded (org, channel) only while it still links this repository and the owner is a member."""
    try:
        current = _offer(db, root_id)
        if current is None:
            return None
        found, _ = current
        return found["org"], found["conv"]
    except (sqlite3.Error, ValueError, TypeError):
        return None


def offered(db: DB, root_id: str) -> bool:
    return offered_channel(db, root_id) is not None


def log_delete_state(db: DB, root_id: str) -> str | None:
    """Where the delete stands for the person's own account, even after reopening: None when
    nothing is owed (nothing was uploaded or the server confirmed the delete), ``waiting``
    when the delete is queued and goes as soon as the server answers, ``unconfirmed`` when it is not known
    to be queued or the server refused it: switching private again queues it once more."""
    found = row(db, root_id)
    if not found:
        return None
    # A sign-out clears the row's organization, but the deletes its owner queued stay in the outbox: those of
    # the account signed in to each organization now still owe what they owed (another account's say nothing).
    states = {org: last for org, _, last in _recorded_deletes(db, root_id, private=bool(found["private"]))}
    if found["private"] and found["org"] and found["status_at"] and found["org"] not in states:
        return "unconfirmed"  # No delete recorded for this account, or its identity is unknown.
    if any(state not in ("waiting", "sent") for state in states.values()):
        return "unconfirmed"
    return "waiting" if "waiting" in states.values() else None


def _last_delete(c: sqlite3.Connection, org: str, root_id: str, owner: str) -> str | None:
    """The state of ``owner``'s latest delete row of the session in ``org`` (None: they queued none)."""
    last = c.execute("SELECT state FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' AND tail=? "
                     "ORDER BY seq DESC LIMIT 1", (doc(org, root_id), owner, LOG_DELETE)).fetchone()
    return last["state"] if last else None


def _delete_refused(db: DB, org: str, root_id: str, owner: str) -> bool:
    # Waiting deletes already precede new publications in the ordered outbox.
    return _last_delete(db.conn, org, root_id, owner) not in (None, "waiting", "sent")


def _recorded_deletes(db: DB, root_id: str, *, private: bool) -> list[tuple[str, str, str]]:
    """Latest delete per signed-in account, including uploads still owed a private switch's delete."""
    suffix = doc("", root_id)
    docs = db.conn.execute("SELECT DISTINCT doc FROM plan_outbox WHERE kind='session' AND tail=? "
                           "AND substr(doc, -?) = ?", (LOG_DELETE, len(suffix), suffix)).fetchall()
    states = {}
    for (where,) in docs:
        org = where[:-len(suffix)]
        owner = _owner(db, org) if org else None
        if owner and (last := _last_delete(db.conn, org, root_id, owner)):
            states[org, owner] = last
    # Sign-out removes the public offer. Even without a confirmed head, a first
    # append may have reached the server after an older delete was sent.
    if private:
        uploads = db.conn.execute(
            "SELECT org, owner, device FROM chat_log_heads WHERE root_id=? AND head>0 "
            "UNION SELECT org, owner, device FROM chat_log_attempts WHERE root_id=?",
            (root_id, root_id)).fetchall()
        if uploads:
            from brindle.pro import audit_chain

            try:
                device = chat_cache.device_id(create=False)
            except (OSError, RuntimeError, audit_chain.AuditError):
                device = None
            for org, owner, recorded in uploads:
                if owner != _owner(db, org) or states.get((org, owner)) not in (None, "sent"):
                    continue
                if device is None:
                    # Warn the owner, but do not authorize a delete on an unknown device.
                    states[org, owner] = "device_unknown"
                elif recorded == device:
                    states[org, owner] = "unconfirmed"
    return [(org, owner, state) for (org, owner), state in states.items()]


def tell_session_changed(db: DB, org: str, root_id: str) -> None:
    """The app's session context reads the session again (what it shows of the offer and the owed delete)."""
    bus.publish(db, "chat.changed", org=org, what="session", root_id=root_id, session=root_id)


def note_offered(db: DB, root_id: str, org: str, conv: str, *, address: str | None = None,
                 account: Account | None = None) -> bool:
    """The uploader's check found the session offered in channel ``conv`` of ``org``. Whether it was not
    offered there before (a ``start`` is due: the first offer, offered again, or in another organization or
    channel). A private session stays private.

    A new start shares the transcript only from its end now: nothing written before the offer is uploaded to
    its new audience. When that end can't be read, the error is raised and nothing is saved, so the session
    stays unoffered until the uploader's next check can read it. A failed move away from a standing offer
    finishes that offer first, so a return to it is a new start too, never a resumption over the gap.

    ``address``: the session's repository address the uploader chose ``conv`` for (``_context``). The cache
    may have lost that channel since the choice (and retired the offer, ``chat_cache._retire_offers``): it is
    checked again in the transaction that records it, still linked to ``address`` with someone signed in,
    and a choice that no longer holds records nothing. Nor does one made for an ``account`` that is not the
    organization's any more: the next owner, or the next activation, decides for itself."""
    with _lock(root_id):
        with db.tx() as c:
            if _is_shell(db.get_agent(root_id)) or not _stands(db, account):
                return False
            owner = _owner(db, org)
            if owner and _delete_refused(db, org, root_id, owner):
                return False
            if address is not None and (owner is None
                                        or conv not in chat_cache.linked_channels(db, org, address)):
                return False
            before = c.execute("SELECT org, conv, private, log_seq FROM chat_sessions WHERE root_id=?",
                               (root_id,)).fetchone()
            if before is not None and before["private"]:
                return False
            standing = bool(before is not None and before["conv"])
            start = not standing or before["org"] != org or before["conv"] != conv
            fields: dict[str, Any] = {"org": org, "conv": conv}
            failed: OSError | None = None
            if start:
                try:
                    end = _transcript_end(db, root_id)
                except OSError as e:
                    failed = e
                else:
                    fields["log_seq"] = max(int((before["log_seq"] if before else 0) or 0), end)
            if failed is None:
                _save(c, root_id, **fields)
                if start:   # a new audience: what was made for an earlier offer is stale, even the same channel's
                    _switches[root_id] = _switches.get(root_id, 0) + 1
                return start
            old_org = before["org"] if standing else None
            finish = _finish_body(db, root_id, old_org, before["conv"]) if standing else None
            if standing:
                # Committed on its own, before the optional finish: the old offer is closed whatever happens
                # to that write, so a return to it is a new start.
                _save(c, root_id, conv="")
        if finish is not None:
            # Still under the lock, so no switch or new offer lands between the clear and this write.
            try:
                with db.tx():
                    _queue(db, old_org, finish[0], root_id, "/status", finish[1])
            except sqlite3.Error:
                log.debug("brindle: couldn't queue a session's finish", exc_info=True)
                finish = None
    if finish is not None:
        _queued(root_id)
    raise failed


def _finish_body(db: DB, root_id: str, org: str, conv: str) -> tuple[str, dict[str, Any]] | None:
    """Close the old channel from its status snapshot even if retirement already cleared conv."""
    owner = _owner(db, org)
    found = row(db, root_id)
    if owner is None or not found or found["org"] != org or _is_shell(db.get_agent(root_id)):
        return None
    body = _private_finish(db, root_id, {**found, "conv": conv}, owner, keep_waiting=True)
    return (owner, body) if body else None


# -- what the session is doing ----------------------------------------------------------------------


def state_of(db: DB, root_id: str) -> str:
    """brindle's own state as the server's: ``working``, ``waiting_owner`` or ``idle``."""
    from brindle import agents

    root = db.get_agent(root_id)
    if root is None:
        return "idle"
    members = agents.tree(db, root_id)
    ap = db.get_autopilot(root_id)
    if (ap is not None and ap.question) or any(db.hook_permission_request(m.id) is not None for m in members):
        return "waiting_owner"
    if any(m.status == "processing" for m in members if m.status not in ("paused", "done", "failed")):
        return "working"
    return "idle"


def _milestone(db: DB, root_id: str) -> str | None:
    passed = [m.title for m in db.milestones(root_id) if m.status == "passed"]
    return passed[-1][:200] if passed else None


def plan_of(db: DB, root_id: str) -> str | None:
    """The plan the session builds, as Active work names it (server.md's ``Work.plan``, UC-17): the Library
    document of its newest live plan shared with the team, or None. Only a shared plan is named: a teammate
    can open nothing else, and the board matches a Building card to its session by this id (UC-51)."""
    found = db.conn.execute(
        "SELECT sh.doc_id FROM plans p JOIN plan_shares sh ON sh.plan_id=p.id"
        " WHERE p.root_id=? AND sh.doc_id IS NOT NULL AND p.state IN ('open','redirected','approved')"
        " AND NOT EXISTS (SELECT 1 FROM plan_unshares u WHERE u.doc_id=sh.doc_id)"
        " ORDER BY p.created_at DESC LIMIT 1", (root_id,)).fetchone()
    return str(found[0])[:128] if found else None


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return slug[:16].strip("-")


def default_tag(branch: str, repo: str, root_id: str) -> str:
    """The tag brindle proposes when the person typed none: the branch's last part, else the repository's
    name, as the server's pattern allows; else one made from the session id."""
    for text in (branch.rsplit("/", 1)[-1], repo.rsplit("/", 1)[-1]):
        if TAG.match(slug := _slug(text)):
            return slug
    return "s-" + re.sub(r"[^a-z0-9]", "", root_id.lower())[:14]


def status_body(db: DB, root_id: str, event: str) -> dict[str, Any]:
    """The status of server.md, "Routes: sessions and Active work (s1)", as ``event`` sends it. The session
    must have a row (``note_offered``) and a repository with an address."""
    from brindle import sessions

    found = row(db, root_id) or {}
    root = db.get_agent(root_id)
    if _is_shell(root):
        raise ValueError("shell sessions have no Team chat status")
    ws = db.get_workspace(root.workspace_id) if root else None
    address = chat_cache.repo_address(ws.repo_root) if ws else None
    if root is None or ws is None or not address:
        raise ValueError("the session has no repository address")
    branch = ws.branch or address.rsplit("/", 1)[-1]
    tag = found.get("tag") or default_tag(branch, address, root_id)
    # The server's bounds (StatusIn): branch 255, goal 500, milestone 200, blocked_on 500.
    body: dict[str, Any] = {"repo": address, "branch": branch[:255], "tag": tag,
                            "goal": (sessions.goal_line(db, root) or "")[:500], "conv": found.get("conv") or "",
                            "event": event}
    if event == "finish":
        body["state"] = "finished"
        return body
    body["state"] = state_of(db, root_id)
    if milestone := _milestone(db, root_id):
        body["milestone"] = milestone[:200]
    ap = db.get_autopilot(root_id)
    if ap is not None and ap.question:
        body["blocked_on"] = " ".join(ap.question.split())[:200]
    if plan := plan_of(db, root_id):
        body["plan"] = plan
    return body


def _queue(db: DB, org: str, owner: str, root_id: str, tail: str, body: dict) -> str:
    """One row written to the session's outbox doc. Its key (``client_id``)."""
    if tail == "/status":
        # Bind even a finish to the account receiving this row, after any offer changes.
        body = {**body, **request_fields(db, root_id, org, owner)}
    key = uuid.uuid4().hex
    plan_outbox.queue_chat(db, owner, doc(org, root_id), (key, tail, body), kind="session")
    return key


def _queued(root_id: str) -> None:
    hook = on_queued
    if hook is not None:
        try:
            hook(root_id)
        except Exception:  # noqa: BLE001 - the link's next tick sends it
            log.debug("brindle: couldn't wake the chat link", exc_info=True)


def queue_status(db: DB, root_id: str, event: str, now: float | None = None, *,
                 account: Account | None = None) -> bool:
    """Queue a status row for an offered session, only while ``account`` (when given) stands. Whether one
    was queued."""
    switches = _switches.get(root_id, 0)
    first = _offer(db, root_id, finishing=event == "finish")
    if first is None:
        return False
    body = None if event == "finish" else status_body(db, root_id, event)
    with _lock(root_id):
        # A non-finish body was built before this lock: the person may have gone private (purging what waited, and
        # queuing the finish), shared again and been offered elsewhere, or the session may have finished
        # since. The offer is read again here and must be the one the body was built for (no switch since, and
        # the same organization, conversation and account); a body built for an offer that is gone is dropped.
        current = _offer(db, root_id, finishing=event == "finish")
        if current is None or _switches.get(root_id, 0) != switches or (
                current[0]["org"], current[0]["conv"], current[1]) != (first[0]["org"], first[0]["conv"], first[1]):
            return False
        found, owner = current
        if body is None:
            # The offer may have ended because the origin changed. Never read live fields to close it.
            body = _private_finish(db, root_id, found, owner, keep_waiting=True)
            if body is None:
                with db.tx() as c:
                    if _stands(db, account):
                        _save(c, root_id, conv="")
                return False
        elif found["tag"]:  # A rename may have committed while the body was being built.
            body["tag"] = found["tag"]
        sent = {"state": body["state"], "milestone": body.get("milestone"), "plan": body.get("plan"),
                "finished": event == "finish"}
        if "published" in found["sent"]:
            sent["published"] = found["sent"]["published"]      # what the server holds stays known
        with db.tx() as c:
            if not _stands(db, account):
                return False
            _queue(db, found["org"], owner, root_id, "/status", body)
            _save(c, root_id, sent=sent, status_at=now if now is not None else time.time(),
                  **({"conv": ""} if event == "finish" else {}))
    _queued(root_id)
    return True


def _queue_events(db: DB, root_id: str, events: list[dict]) -> int:
    """Queue log events for an offered session, masked again, in batches, inside the caller's
    transaction. How many were queued (the caller wakes the link once it commits)."""
    current = _offer(db, root_id)
    if not events or current is None:
        return 0
    found, owner = current
    kept = [{**mask_data(e), "v": 1, "masked": 1} for e in events]
    for i in range(0, len(kept), LOG_BATCH):
        _queue(db, found["org"], owner, root_id, "/log", {"events": kept[i:i + LOG_BATCH]})
    return len(kept)


# -- the person's switch ----------------------------------------------------------------------------


LOG_DELETE = "/log/delete"      # the outbox row that deletes a session's uploaded log (kept until delivered)
_DROPPABLE = "kind='session' AND state IN ('waiting','refused') AND tail IN ('/status','/log')"
# The status fields a delivered status is remembered by (``sent["published"]``), all a private finish repeats.
PUBLISHED = ("repo", "branch", "tag", "goal", "conv")


def _private_finish(db: DB, root_id: str, before: dict[str, Any], owner: str, *,
                    keep_waiting: bool = False) -> dict[str, Any] | None:
    """A ``finish`` built only from what the server is known or may be known to
    hold, never from the session as it is now (a goal set since would be published by the very switch that
    withdraws it). Read before the switch drops the waiting rows. Only evidence of the offer the session stands
    in now counts (its organization and channel): a reopening clears the record, and older receipts say nothing
    of this offer. A status the server confirmed for it: that status again, finished. None confirmed but one
    sent whose answer never came: a minimal close, that status's repository, branch and tag with no goal.
    Retirement keeps queued statuses ahead of the close, so even an unattempted start needs that minimal
    close. The private switch drops them. Otherwise None: the server holds nothing of this offer to close."""
    conv = before["conv"]
    if not conv:
        # A local finish clears conv before delivery. Recover only the channel of a
        # still-waiting close, never its unsent goal or a receipt from an older offer.
        closing = db.conn.execute(
            "SELECT json_extract(payload, '$.conv') FROM plan_outbox "
            "WHERE doc=? AND owner=? AND kind='session' AND tail='/status' "
            "AND state='waiting' AND json_extract(payload, '$.event')='finish' "
            "ORDER BY seq DESC LIMIT 1", (doc(before["org"], root_id), owner)).fetchone()
        if not closing or not closing[0]:
            return None
        conv = closing[0]
    published = before["sent"].get("published")
    if (isinstance(published, dict) and published.get("org") == before["org"]
            and published.get("conv") == conv):
        base, goal = published, published.get("goal") if isinstance(published.get("goal"), str) else ""
    else:
        tried = db.conn.execute("SELECT payload FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' "
                                "AND tail='/status' AND state='waiting' AND (attempted=1 OR ?) "
                                "AND json_extract(payload, '$.conv')=? ORDER BY seq DESC LIMIT 1",
                                (doc(before["org"], root_id), owner, keep_waiting, conv)).fetchone()
        if tried is None:
            return None
        base, goal = json.loads(tried["payload"]), ""
    fields = {k: base[k] for k in ("repo", "branch", "tag", "conv") if isinstance(base.get(k), str)}
    if not {"repo", "branch", "tag"} <= fields.keys():
        return None
    return {**fields, "goal": goal, "event": "finish", "state": "finished"}


def _transcript_end(db: DB, root_id: str) -> int:
    """The seq of the last event in a native session's transcript (0: none, or not a native session)."""
    from brindle.native import events as native_events

    root = db.get_agent(root_id)
    if root is None or root.provider != "native" or not root.transcript_path:
        return 0
    return native_events.last_seq(root.transcript_path)


def set_private(db: DB, root_id: str, private: bool, org: str | None = None) -> dict[str, Any]:
    """The person's switch. Private: nothing more is uploaded at once (every row still waiting is dropped,
    except a log delete), and a session that had sent a status sends ``finish`` (``_private_finish``: only
    what the server already holds, none when nothing reached it); when ``delete_log`` says
    so, the delete of the uploaded log is queued in the same transaction as the switch, so a cut-off or a
    restart cannot leave a private session whose log is still there (``send_row`` delivers it). A delete the
    signed-in account queued before a sign-out (which clears the row's organization) and that is not known
    to have gone is queued again too. Returns
    ``{"private", "delete_log", "org", "delete_id"}`` (``delete_id``: the key of this person's delete row,
    or None). Not private, made in ``org``: that is the person's consent to share a session older than chat,
    for that organization and its current activation only. Committed under ``privacy_locks``, so it waits
    for a dispatch in any process that read this session's privacy under them."""
    with privacy_locks(db, [root_id]):
        before = row(db, root_id)
        # An offer keeps its organization even after finish clears the channel. Preserve its
        # publication record for a later private switch. A tag alone still needs explicit consent.
        if not private and before and not before["private"] and before["org"]:
            return {"private": False, "delete_log": False, "org": before["org"]}
        _switches[root_id] = _switches.get(root_id, 0) + 1
        if private:
            delete_log = bool(before and before["org"] and before["status_at"])
            finish = None
            owner = _owner(db, before["org"]) if before and before["org"] else None
            delete_id = None
            owed = [(o, who) for o, who, last in _recorded_deletes(db, root_id, private=True)
                    if last not in ("sent", "device_unknown") and not (delete_log and o == before["org"])]
            with db.tx() as c:
                for o, who in owed:
                    waiting = c.execute(
                        "SELECT client_id FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' "
                        "AND tail=? AND state='waiting' ORDER BY seq LIMIT 1",
                        (doc(o, root_id), who, LOG_DELETE)).fetchone()
                    key = waiting["client_id"] if waiting else _queue(db, o, who, root_id, LOG_DELETE, {})
                    delete_id = delete_id or key
                if before and before["org"]:
                    where = doc(before["org"], root_id)
                    waiting = c.execute(
                        "SELECT seq, client_id FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' "
                        "AND tail=? AND state='waiting' ORDER BY seq LIMIT 1",
                        (where, owner, LOG_DELETE)).fetchone()
                    if not before["private"]:
                        if delete_log and owner and not waiting:
                            finish = _private_finish(db, root_id, before, owner)
                        # A previous switch already sanitized the close ahead of its pending delete.
                        # Reopening can only have added new uploads behind that delete.
                        c.execute(f"DELETE FROM plan_outbox WHERE doc=? AND {_DROPPABLE} "
                                  "AND NOT (owner=? AND seq<? AND tail='/status' AND state='waiting' "
                                  "AND json_extract(payload, '$.event') IS 'finish')",
                                  (where, owner, waiting["seq"] if waiting else 0))
                    if finish is not None and owner:
                        _queue(db, before["org"], owner, root_id, "/status", finish)
                    if delete_log and owner:
                        # This person's own waiting delete is the one owed; another account's is not.
                        delete_id = waiting["client_id"] if waiting else _queue(
                            db, before["org"], owner, root_id, LOG_DELETE, {})
                # Decisions the session queued for the Library while it was public are withdrawn too; a
                # switch back to public does not revive them (they stay recorded on this machine).
                knowledge.cancel_session_decisions(c, root_id)
                _save(c, root_id, private=1, conv="", pending="[]")
            org_now = (before["org"] if before else None) or (owed[0][0] if owed else None)
            delete_log = delete_log or bool(owed)
            if finish is not None or delete_log:
                _queued(root_id)
            return {"private": True, "delete_log": delete_log, "org": org_now, "delete_id": delete_id}
        # What was written while private is never uploaded: the transcript read from here on starts at its
        # end now. Kept in the row, so the uploader's cached follower and a restart both start there.
        boundary = max(int((before or {}).get("log_seq") or 0), _transcript_end(db, root_id))
        with db.tx() as c:
            # Only a confirmed delete changes the server's log head.
            # ``shared``: the person's own choice, the one thing that offers a session older than chat. It
            # holds for the organization and the chat activation (``on_since``) it was made in, no other.
            consent = {"org": org, "on_since": chat_cache.person(db, org, "on_since")} if org else None
            _save(c, root_id, private=0, conv="", sent={"shared": consent} if consent else {},
                  status_at=None, session_conv=None, log_seq=boundary)
        return {"private": False, "delete_log": False, "org": before["org"] if before else None}


def _validate_tag(tag: str) -> None:
    if not TAG.match(tag):
        raise ValueError("a tag is 1 to 16 lower-case letters, digits and dashes, starting with a letter or digit")


def set_tag(db: DB, root_id: str, tag: str) -> None:
    """A local tag is metadata only. It grants no consent and changes no published status."""
    _validate_tag(tag)
    with db.tx() as c:
        _save(c, root_id, tag=tag)


def confirm_tag(db: DB, root_id: str, tag: str, org: str, owner: str, conv: str) -> bool:
    """Commit under the caller's delivery and session locks, checking cache ownership in the write."""
    _validate_tag(tag)
    with db.tx() as c:
        found = row(db, root_id)
        if (not found or found["private"] or found["org"] != org or found["conv"] != conv
                or _owner(db, org) != owner):
            return False
        _save(c, root_id, tag=tag)
        published = found["sent"].get("published")
        if isinstance(published, dict) and published.get("org") == org and published.get("conv") == conv:
            _save(c, root_id, sent={**found["sent"], "published": {**published, "tag": tag}})
        # A normal close clears conv before dispatch. Preserve the rename in waiting
        # rows now, leaving any earlier offer through its finish untouched.
        where = doc(org, root_id)
        c.execute("UPDATE plan_outbox SET payload=json_set(payload, '$.tag', ?) "
                  "WHERE owner=? AND doc=? AND kind='session' AND tail='/status' AND state='waiting' "
                  "AND json_extract(payload, '$.conv')=? AND seq > ("
                  "SELECT coalesce(max(seq), 0) FROM plan_outbox WHERE owner=? AND doc=? "
                  "AND kind='session' AND tail='/status' AND state='waiting' "
                  "AND json_extract(payload, '$.event')='finish')", (tag, owner, where, conv, owner, where))
        return True


def forget(db: DB, root_id: str) -> None:
    """The session is gone from this machine: its row, and its rows still waiting in the outbox."""
    found = row(db, root_id)
    with db.tx() as c:
        if found and found["org"]:
            c.execute(f"DELETE FROM plan_outbox WHERE doc=? AND {_DROPPABLE}", (doc(found["org"], root_id),))
        c.execute("DELETE FROM chat_sessions WHERE root_id=?", (root_id,))
        c.execute("DELETE FROM chat_log_heads WHERE root_id=?", (root_id,))
        c.execute("DELETE FROM chat_log_attempts WHERE root_id=?", (root_id,))


# -- permission events (section 5.13) ---------------------------------------------------------------


def _pending(found: dict | None) -> list[dict]:
    try:
        got = json.loads((found or {}).get("pending") or "[]")
    except ValueError:
        return []
    return [p for p in got if isinstance(p, dict) and isinstance(p.get("id"), str)] if isinstance(got, list) else []


# (org, channel, owner, switch generation, owner token) a hold was made under.
HoldOffer = tuple[str, str, str, int, "str | None"]


def permission_offer(db: DB, root_id: str) -> HoldOffer | None:
    """The offer a hold made now may be published to, read before the hold is made: its organization,
    channel, owner, the session's switch generation and the organization's owner token
    (``chat_cache.owner_token``). None when the session is not offered then: a hold made while private, or
    with no audience, is never published, whatever the session becomes later."""
    switches = _switches.get(root_id, 0)    # read first: a switch from here on changes it
    try:
        with db.snapshot():     # the offer and the token of one moment
            current = _offer(db, root_id)
            if current is None:
                return None
            found, owner = current
            return found["org"], found["conv"], owner, switches, chat_cache.owner_token(db, found["org"])
    except (sqlite3.Error, ValueError, TypeError):
        return None


def publish_permission(db: DB, root_id: str, hold: dict[str, Any], offer: HoldOffer | None) -> None:
    """A ``permission_request`` event for a hold of an offered session (section 5.13, item 1), published
    only to ``offer``, the one the hold was made under (``permission_offer``), and only while it has stood
    since without a break: the same organization, channel and owner, and no switch or new offer between
    (the generation), and no other account signed in between, even one gone since (the owner token, kept in
    the database every process shares). Checked under
    ``privacy_locks``, so no switch in any process lands between, and in the transaction that queues, so no
    cache write in any process (another account signed in, the channel lost) lands between either."""
    if offer is None or not isinstance(hold.get("id"), str):
        return
    org, conv, owner, switches, token = offer
    event = {"kind": "permission_request", "id": hold["id"],
             "question": str(hold.get("question") or hold.get("detail") or "")[:2000],
             "tool": str(hold.get("tool") or hold.get("kind") or "")[:200],
             "state": "pending", "waits_on": hold.get("waits_on") or owner}
    queued = 0
    with privacy_locks(db, [root_id]):
        with db.tx() as c:
            current = _offer(db, root_id)
            if current is None or _switches.get(root_id, 0) != switches or (
                    current[0]["org"], current[0]["conv"], current[1]) != (org, conv, owner) or (
                    chat_cache.owner_token(db, org) != token):
                return
            pending = _pending(current[0])
            if any(p["id"] == hold["id"] for p in pending):
                return
            queued = _queue_events(db, root_id, [event])
            if queued:
                _save(c, root_id, pending=json.dumps([*pending, {"id": hold["id"], "agent": hold.get("agent")}]))
    if queued:
        _queued(root_id)


def publish_permission_state(db: DB, root_id: str, request_id: str, state: str, *,
                             account: Account | None = None) -> None:
    """``permission_state`` with the hold's id and ``answered`` or ``expired`` (section 5.13, item 2), only
    while ``account`` (when given) stands."""
    queued = 0
    with _lock(root_id):
        found = row(db, root_id)
        pending = _pending(found)
        with db.tx() as c:
            if not _stands(db, account):
                return
            if found is not None:
                _save(c, root_id, pending=json.dumps([p for p in pending if p["id"] != request_id]))
            if offered(db, root_id):
                queued = _queue_events(db, root_id, [{"kind": "permission_state", "id": request_id,
                                                      "state": state if state in PERMISSION_STATES else "expired"}])
    if queued:
        _queued(root_id)


def settle_permissions(db: DB, root_id: str, holds: Any, account: Account | None = None) -> int:
    """Each published request whose hold has left ``holds`` (``daemon.holds.Holds``) gets its
    ``permission_state``: ``answered`` when its hook took the person's answer, else ``expired``. How many."""
    settled = 0
    for p in _pending(row(db, root_id)):
        agent = p.get("agent")
        if isinstance(agent, str) and holds.held(agent, p["id"]) is not None:
            continue
        publish_permission_state(db, root_id, p["id"], "answered" if holds.outcome(p["id"]) == "consumed" else "expired",
                                 account=account)
        settled += 1
    return settled


# -- mail in: a teammate's message to a session (section 5.11) -------------------------------------


def _who(by: dict) -> tuple[str, str, str | None]:
    """(kind, handle, tag) of a message's ``by``, for wake.remote_sender."""
    kind = {"person": "person", "agent": "agent", "slack": "slack"}.get(str(by.get("kind") or ""), "person")
    if by.get("session"):
        kind = "supervisor"
    handle = str(by.get("handle") or by.get("name") or by.get("sub") or "someone")
    return kind, handle, (str(by["tag"]) if by.get("tag") else None)


def _cached_message(db: DB, org: str, conv: str, seq: int, *, thread: int = 0) -> dict | None:
    # An edit leaves the old text in place until the link finishes its reread.
    found = db.conn.execute("SELECT message FROM chat_messages m WHERE org=? AND conv=? AND thread=? AND seq=? "
                            "AND kind='message' AND deleted=0 AND NOT EXISTS (SELECT 1 FROM chat_rereads r "
                            "WHERE r.org=m.org AND r.conv=m.conv AND r.root=m.thread AND r.target=m.seq)",
                            (org, conv, thread, seq)).fetchone()
    try:
        message = json.loads(found[0]) if found and found[0] else None
        return message if isinstance(message, dict) else None
    except ValueError:
        return None


def has_channel_session(db: DB, org: str, conv: str) -> bool:
    """Cheap prefilter for reading replies. Each recipient's offer is validated at delivery."""
    return db.conn.execute("SELECT 1 FROM chat_sessions WHERE org=? AND conv=? AND private=0 LIMIT 1",
                           (org, conv)).fetchone() is not None


def _question_before(db: DB, org: str, conv: str, root: int, thread_seq: int) -> dict:
    """The question a reply at ``thread_seq`` of thread ``root`` answers: the newest message of kind
    ``question`` before it, the root or a cached reply (mock.html's "Generation numbers": a question
    asked as a reply in another message's thread). {} for none, and {} while the cache does not hold
    every reply before it: the newest question it holds may not be the one answered."""
    if chat_cache.thread_head(db, org, conv, root) < int(thread_seq) - 1:
        return {}
    row = db.conn.execute("SELECT message FROM chat_messages WHERE org=? AND conv=? AND thread=? AND seq<? "
                          "AND message!='' AND json_extract(message, '$.kind')='question' ORDER BY seq DESC LIMIT 1",
                          (org, conv, int(root), int(thread_seq))).fetchone()
    if row is not None:
        try:
            return json.loads(row[0])
        except ValueError:
            return {}
    asked = _cached_message(db, org, conv, root) or {}
    return asked if asked.get("kind") == "question" else {}


def _mentions(message: dict, me: str) -> dict[str, str]:
    text = message.get("text")
    if not isinstance(text, str) or not text:
        return {}
    return {m["session"]: text for m in message.get("mentions") or []
            if isinstance(m, dict) and m.get("sub") == me and isinstance(m.get("session"), str)}


_mail_locks = [threading.Lock() for _ in range(64)]


def _mail_lock(org: str, conv: str, pointer: int) -> threading.Lock:
    """Held while one event is delivered: the next connection's attempt and the first one still
    in flight (blocked on a pane) then never both deliver it."""
    key = f"{org}\0{conv}\0{pointer}".encode()
    return _mail_locks[int.from_bytes(hashlib.sha256(key).digest()[:4], "big") % len(_mail_locks)]


def deliver_mail(db: DB, org: str, conv: str, events: list[dict], me: str | None,
                 fill: Callable[[int, int], Any] | None = None, live: Callable[[], bool] | None = None,
                 *, owed: bool = False) -> int:
    """Newly applied events of a conversation: a message that mentions one of the person's own offered
    sessions is queued for that session's lead, and a reply in a thread answering a question a session
    asked there (its root, or a reply before it) is a notice to it; both through ``gates.tell_remote``, as a
    teammate's information. ``fill(root, through)`` first reads a thread's replies into the cache, through
    reply ``through``, to resolve mentions and any preceding question. ``live()``
    (``ChatLink.still_member`` for the membership the events were applied in) is checked before each
    delivery: once the person left or was removed, nothing more is queued, though the cache may still
    hold the conversation while it is dropped. Top-level mentions and thread pointers share a receipt
    per session, recorded with the inbox row that queues the message. A failed or discarded thread read
    leaves the reply owed until it is delivered or known deleted or cut. With ``owed``, skip events
    that are no longer owed. Returns how many were queued."""
    if not me:
        return 0
    still = live or (lambda: True)
    filled: set[int] = set()
    try:
        name = json.loads((chat_cache.conv_row(db, org, conv) or {}).get("row") or "{}").get("name") or None
    except (ValueError, AttributeError):
        name = None
    queued = 0
    for e in events:
        if e.get("t") == "message":
            seq = e.get("seq")
            if not isinstance(seq, int) or seq <= 0 or (not owed and not chat_cache.mentions_session(e, me)):
                continue
            thread = 0
            ref = f"chat:{e.get('id') or conv + ':' + str(seq)}"
        elif e.get("t") == "thread" and isinstance(e.get("root"), int) and isinstance(e.get("seq"), int):
            seq = int(e.get("thread_seq") or 0)
            if e["root"] <= 0 or seq <= 0:
                continue
            if owed and (chat_cache.owed_state(db, org, conv, e["seq"]) or (True, set()))[0]:
                continue        # not owed, or settled already: the fill is not needed for it
            if fill is not None and e["root"] not in filled:
                filled.add(e["root"])
                # Once per thread, through its newest reply among these, so each finds the question before it.
                fill(e["root"], max(int(t.get("thread_seq") or 0) for t in events
                                    if t.get("t") == "thread" and t.get("root") == e["root"]))
            thread = e["root"]
            ref = f"chat:{conv}:{thread}:{seq}"
        else:
            continue
        with _mail_lock(org, conv, e["seq"]):
            state = chat_cache.owed_state(db, org, conv, e["seq"])
            if (state is None and owed) or (state is not None and state[0]):
                continue    # delivered meanwhile by another attempt, or not owed to a later one
            message, asked = e, {}
            if thread:
                message = _cached_message(db, org, conv, seq, thread=thread) or {}
                if state is not None and not message:
                    if chat_cache.reply_gone(db, org, conv, thread, seq):
                        chat_cache.owed_settled(db, org, conv, e["seq"])
                    # Owed until the reply is read (a failed, discarded or held read), its answer notice
                    # too: a direct mention gives the asker the reply itself instead of that notice.
                    continue
                asked = _question_before(db, org, conv, thread, seq)
            done = state[1] if state is not None else set()
            pointer = e["seq"] if state is not None else None
            got, stopped = _deliver_one(db, org, conv, e, message, asked, thread, seq, ref, me, name, still,
                                        done, pointer=pointer)
        queued += got
        if stopped:
            return queued
    return queued


def _deliver_one(db: DB, org: str, conv: str, e: dict, message: dict, asked: dict, thread: int, seq: int,
                 ref: str, me: str, name: str | None, still: Callable[[], bool], done: set[str], *,
                 pointer: int | None = None) -> tuple[int, bool]:
    """One message's mentions and answer notice (``deliver_mail``), skipping the sessions in ``done``; with
    ``pointer``, each session given it is recorded on that owed pointer, in the transaction that queues it
    (``agents.send_message``'s receipt). ``(how many were queued, whether
    it stopped because the person left or another account signed in)``."""
    from brindle import gates

    queued = 0
    by = message.get("by") if isinstance(message.get("by"), dict) else e.get("by")
    by = by if isinstance(by, dict) else {}
    notices = {}
    asker = asked.get("by") if isinstance(asked.get("by"), dict) else {}
    if asker.get("sub") == me and isinstance(asker.get("session"), str):
        _, handle, _ = _who(by)
        notices[asker["session"]] = f"{handle} answered your question in its thread."
    # A direct mention gives the asker the reply itself instead of a second notice.
    mentions = _mentions(message, me)
    notices.update(mentions)
    for root_id, text in sorted(notices.items()):
        if not root_id or root_id in done or offered_channel(db, root_id) != (org, conv):
            continue
        sender = by
        if root_id in mentions:
            # A previous delivery can block on a pane while the message or reply changes.
            current = _cached_message(db, org, conv, seq, thread=thread)
            if current is None and pointer is not None:
                # An edit hides the text until its reread. Leave this event owed, including when
                # earlier sessions already received it. A confirmed deletion needs no further read.
                if thread and chat_cache.reply_gone(db, org, conv, thread, seq):
                    break
                return queued, False
            if not current or (message.get("id") and current.get("id") != message["id"]):
                continue
            text = _mentions(current, me).get(root_id, "")
            if not text or not isinstance(current.get("by"), dict):
                continue
            sender = current["by"]
        if sender.get("sub") == me and sender.get("session") == root_id:
            continue
        kind, handle, tag = _who(sender)
        if not still() or _owner(db, org) != me:
            return queued, True
        receipt = None
        if pointer is not None:
            def receipt(step: str, root_id: str = root_id) -> None:
                # "sent" commits with the inbox row that queues it; from a paste's first pane write on
                # ("pasting") the pane may hold it, unless the pane then refused it ("unwritten").
                chat_cache.owed_delivered(db, org, conv, pointer, root_id, given=step != "unwritten")
        gates.tell_remote(db, root_id, text, kind=kind, handle=handle, tag=tag, channel=name, ref=ref,
                          receipt=receipt)
        queued += 1
    if pointer is not None:
        chat_cache.owed_settled(db, org, conv, pointer)
    return queued, False


# -- the outbox's sender for session rows -----------------------------------------------------------


def _record_head(db: DB, c: sqlite3.Connection, root_id: str, org: str, owner: str, device: str, head: int) -> None:
    # Sign-out can remove the offer while the request is in flight. Keep only the
    # acknowledged sequence for that identity, without recreating the offer.
    c.execute("INSERT OR REPLACE INTO chat_log_heads (root_id, org, owner, device, head) VALUES (?,?,?,?,?)",
              (root_id, org, owner, device, head))
    # The server answered the append or confirmed deletion, including an absent log.
    c.execute("DELETE FROM chat_log_attempts WHERE root_id=? AND org=? AND owner=? AND device=?",
              (root_id, org, owner, device))
    if _owner(db, org) == owner:
        c.execute("UPDATE chat_sessions SET uploaded_seq=? WHERE root_id=? AND org=?", (head, root_id, org))


def confirm_log_delete(db: DB, root_id: str, org: str, owner: str, device: str) -> None:
    """Withdraw pending uploads under the session lock. Keep log_seq so deleted events stay read."""
    with db.tx() as c:
        c.execute("DELETE FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' "
                  "AND tail='/log' AND state IN ('waiting','refused')", (doc(org, root_id), owner))
        # A direct confirmation satisfies the current refusal. Leave any newer
        # waiting delete in place so it still precedes subsequent publications.
        cleared = c.execute(
            "UPDATE plan_outbox SET state='sent', code=NULL, sent_at=? WHERE state='refused' AND seq=("
            "SELECT MAX(seq) FROM plan_outbox WHERE doc=? AND owner=? AND kind='session' AND tail=?)",
            (time.time(), doc(org, root_id), owner, LOG_DELETE)).rowcount
        _record_head(db, c, root_id, org, owner, device, 0)
    if cleared:
        tell_session_changed(db, org, root_id)


def send_row(db: DB, api: Any, root_id: str, tail: str, body: dict, *,
             account: tuple[str, str] | None = None) -> dict:
    """One session row's server call. A log batch's ``first`` is the server's head as it last answered,
    plus one; a status whose tag another live session holds takes the server's suggestion, once."""
    from brindle.pro.chat_link import ChatError

    # The outbox stops on a cut-off but continues past a refusal, including in the
    # pass that first learns of it. Leave later rows waiting for the private switch
    # to withdraw them. The earlier finish must still precede a waiting delete.
    org = account[0] if account else (row(db, root_id) or {}).get("org")
    owner = account[1] if account else (_owner(db, org) if org else None)
    if tail in ("/status", "/log") and org and owner and _delete_refused(db, org, root_id, owner):
        raise ChatError(503, "delete_unconfirmed", "the previous log deletion is unconfirmed")
    if tail == "/log":
        # deliver_chat snapshots waiting rows. A private switch can drop this batch
        # even if the session is public again by the time we take the lock.
        with _lock(root_id):
            if not org or not owner or _owner(db, org) != owner:
                return {}
            found = row(db, root_id)
            if not found or found["private"] or found["org"] != org:
                return {}
            waiting = db.conn.execute(
                "SELECT 1 FROM plan_outbox WHERE doc=? AND owner=? AND client_id=? AND kind='session' "
                "AND tail='/log' AND state='waiting'",
                (doc(org, root_id), owner, body["idempotency_key"])).fetchone()
            if waiting is None:
                return {}
            device = api.device_id()
            # Only installations predating per-device heads need the old session counter.
            # Once any identity has a record, a different identity starts at zero.
            saved = db.conn.execute(
                "SELECT MAX(CASE WHEN org=? AND owner=? AND device=? THEN head ELSE 0 END) "
                "FROM chat_log_heads WHERE root_id=?", (org, owner, device, root_id)).fetchone()[0]
            head = found["uploaded_seq"] if saved is None else saved
            if not head:
                # Commit before transport. A lost answer must leave deletion owed
                # without advancing the sequence used to resend this batch.
                with db.tx() as c:
                    c.execute("INSERT OR IGNORE INTO chat_log_attempts (root_id, org, owner, device) "
                              "VALUES (?,?,?,?)", (root_id, org, owner, device))
            reply = api.log_append(root_id, {**body, "first": head + 1})
            if isinstance(reply.get("head"), int):
                with db.tx() as c:
                    _record_head(db, c, root_id, org, owner, device, reply["head"])
            return reply
    if tail == "/status":
        # The status route takes no key and refuses a field it does not know; a repeat of one is harmless.
        key = body.get("idempotency_key")
        body = {k: v for k, v in body.items() if k != "idempotency_key"}
        # deliver_chat snapshots waiting rows: the person's switch to private may have dropped this one since
        # (its body would republish the goal and a blocked question). A finish it queued is a row of its own
        # and is still there, so it is sent.
        # The check and each call (the suggested-tag one too) are held under the switch's lock, as a log batch's
        # are, so the switch cannot land between them.
        changed = None
        with _lock(root_id):
            found = row(db, root_id)
            if key is not None and (not found or not found["org"] or db.conn.execute(
                    "SELECT 1 FROM plan_outbox WHERE doc=? AND client_id=? AND kind='session' "
                    "AND tail='/status' AND state='waiting'", (doc(found["org"], root_id), key)).fetchone() is None):
                return {}
            # A queued renewal can predate a rename. A finish, even after reopening in
            # the same channel, must carry only the fields captured when closing.
            current = (found and not found["private"] and found["conv"] and found["conv"] == body.get("conv")
                       and body.get("event") != "finish"
                       and (not account or (found["org"], _owner(db, found["org"])) == account))
            if current and found["tag"]:
                body["tag"] = found["tag"]
            if key is not None:
                # From here the server may hold this status even if no answer comes back (``_private_finish``).
                with db.tx() as c:
                    c.execute("UPDATE plan_outbox SET attempted=1, payload=json_set(payload, '$.tag', ?) "
                              "WHERE doc=? AND client_id=? AND kind='session' AND tail='/status'",
                              (body["tag"], doc(found["org"], root_id), key))
            try:
                reply = api.session_status(root_id, body)
            except ChatError as e:
                suggest = e.reply.get("suggest")
                if e.code != "tag_taken" or not isinstance(suggest, str) or not TAG.match(suggest):
                    raise
                body = {**body, "tag": suggest}
                reply = api.session_status(root_id, body)
            if not current:
                return reply
            fields: dict[str, Any] = {}
            if isinstance(reply.get("tag"), str) and TAG.match(reply["tag"]):
                fields["tag"] = reply["tag"]
            if isinstance(reply.get("session_conv"), str):
                fields["session_conv"] = reply["session_conv"]
            with db.tx() as c:
                live = row(db, root_id)
                if (not live or live["private"] or live["org"] != found["org"] or live["conv"] != found["conv"]
                        or (account and _owner(db, account[0]) != account[1])):
                    return reply
                # What the server now holds of the session, for a private switch's finish to repeat and no more.
                held = {k: body[k] for k in PUBLISHED if isinstance(body.get(k), str)}
                fields["sent"] = {**live["sent"], "published": {**held, "tag": fields.get("tag", held.get("tag")),
                                                                "org": found["org"]}}
                if live["tag"] != found["tag"]:
                    fields.pop("tag", None)
                _save(c, root_id, **fields)
                if fields.get("tag") not in (None, found.get("tag")):
                    changed = found.get("org") or ""
        if changed is not None:
            # The session's context read it before the server had one: it reads again.
            bus.publish(db, "chat.changed", org=changed, what="session", root_id=root_id, session=root_id)
        return reply
    if tail == LOG_DELETE:
        # Sent whatever the switch says now: the person made the session private to have it gone. Only the
        # account that queued it may send it, read from the sign-in as it is now (the cache may be gone or
        # another person's); any other leaves it waiting for that account's next sign-in.
        if account:
            from brindle.pro import analysis_docs, chat_link

            try:
                live = chat_link.signed_in_account()
            except analysis_docs.SignInBusy:
                raise ChatError(503, "chat_connecting", "the sign-in could not be read") from None
            if live is None or tuple(live) != tuple(account):
                raise ChatError(503, "account_changed", "the signed-in account is not the one that queued the delete")
        device = api.device_id()
        try:
            reply = api.log_delete(root_id)
        except ChatError as e:
            if e.status != 404:
                raise
            reply = {}      # no log on the server: nothing left to delete
        # Keep batches queued after reopening. They follow this delete in the same pass.
        with _lock(root_id), db.tx() as c:
            if org and owner:
                _record_head(db, c, root_id, org, owner, device, 0)
        return reply
    raise ValueError(f"the session outbox has no route for {tail!r}")


# -- the uploader -----------------------------------------------------------------------------------


def _channel(db: DB, org: str, address: str, prefer: str | None) -> str | None:
    """The channel of ``org`` the person is in whose links name ``address`` (the one the session already
    shows in, if it still does)."""
    found = chat_cache.linked_channels(db, org, address)
    if prefer in found:
        return prefer
    return found[0] if found else None


def started_before_chat(found: dict[str, Any] | None, org: str, on_since: Any, created_at: float) -> bool:
    """Whether a session root made at ``created_at`` started while Team chat was off for ``org`` (before
    its activation ``on_since``) and was neither offered nor shared by the person for that activation since:
    such a session is private without a switch. ``found``: the session's row, as ``row`` reads it."""
    # A row that was never offered and the person never shared is metadata only (a tag): no consent.
    consent = (found or {}).get("sent", {}).get("shared")
    consented = isinstance(consent, dict) and consent == {"org": org, "on_since": on_since}
    metadata_only = found is None or (not found["org"] and not consented)
    return metadata_only and isinstance(on_since, (int, float)) and created_at < on_since


def _context(db: DB, org: str, root_id: str, addresses: dict[str, str | None],
             account: Account | None = None) -> str | None:
    """The full check: the channel a live session is offered in, or None (private, scratch, no address,
    no linked channel, started while chat was off, or anything unknown). ``account``: whom it is for
    (default: whoever is signed in now)."""
    from brindle import scratch

    account = account or _account(db, org)
    root = db.get_agent(root_id)
    found = row(db, root_id)
    if root is None or _is_shell(root) or root.parent_id is not None or (found and found["private"]):
        return None
    ws = db.get_workspace(root.workspace_id)
    if ws is None or scratch.is_scratch(ws.repo_root):
        return None
    on_since = account[3] if account else chat_cache.person(db, org, "on_since")
    if started_before_chat(found, org, on_since, root.created_at):
        with db.tx() as c:     # started while chat was off: private without a switch
            if not _stands(db, account):
                return None     # that was another account's activation: its own pass looks again
            _save(c, root_id, private=1)
        tell_session_changed(db, org, root_id)
        return None
    if ws.repo_root not in addresses:
        addresses[ws.repo_root] = chat_cache.repo_address(ws.repo_root)
    address = addresses[ws.repo_root]
    if not address or account is None:
        return None
    return _channel(db, org, address, found["conv"] if found else None)


def _live_roots(db: DB) -> dict[str, Any]:
    from brindle import agents, sessions, tmux

    panes = tmux.list_panes()
    owners = agents.pane_owners(db, panes)
    out: dict[str, Any] = {}
    for (repo_root,) in db.conn.execute("SELECT DISTINCT repo_root FROM workspaces").fetchall():
        for s in sessions.live(db, repo_root, panes, owners):
            out[s.root.id] = s.root
    return out


def _finish_offer(db: DB, root_id: str, now: float, account: Account | None) -> None:
    # Retire a stale shell offer locally without publishing even a finish.
    with _lock(root_id):
        if _is_shell(db.get_agent(root_id)):
            with db.tx() as c:
                c.execute("UPDATE chat_sessions SET conv='' WHERE root_id=?", (root_id,))
            return
    queue_status(db, root_id, "finish", now, account=account)


def finish_retired(db: DB, org: str, retired: list[tuple[str, str]]) -> None:
    """The cache retired these offers (``(root_id, conv)``) in the commit that lost the session's channel
    (``chat_cache._retire_offers``): the ``finish`` the uploader would have sent for each, queued on its own
    afterwards, so the retirement holds whatever happens to this write. A session made private, offered again
    or never started since gets none; a shell session's offer ends without one."""
    for root_id, conv in retired:
        queued = False
        with _lock(root_id):
            _switches[root_id] = _switches.get(root_id, 0) + 1     # a status built for the old offer is stale
            found = row(db, root_id)
            if (found and not found["private"] and not found["conv"] and found["org"] == org
                    and found["status_at"] and not found["sent"].get("finished")):
                got = _finish_body(db, root_id, org, conv)
                if got is not None:
                    owner, body = got
                    try:
                        with db.tx() as c:
                            _queue(db, org, owner, root_id, "/status", body)
                            _save(c, root_id, sent={**found["sent"], "state": "finished", "finished": True})
                        queued = True
                    except sqlite3.Error:
                        log.debug("brindle: couldn't queue a retired session's finish", exc_info=True)
        if queued:
            _queued(root_id)
        tell_session_changed(db, org, root_id)


class Uploader:
    """Follows each offered session: status on start, state, milestone and finish, a renewal every
    ``RENEW_SECONDS``, and a native session's masked log in batches through the outbox."""

    def __init__(self, db_factory: Any = DB, *, live: Callable[[DB], dict[str, Any]] = _live_roots,
                 holds: Any = None) -> None:
        self._db_factory = db_factory
        self._live = live
        self._holds = holds
        self._followers: dict[str, Any] = {}
        # A finishing session's captured end, kept with the (org, conv) of the offer it was captured for, until
        # its finish is queued: a failed drain is tried again up to that end, never to a later one.
        self._finish_ends: dict[str, tuple[tuple[Any, Any], int]] = {}
        self.org: str | None = None
        # The person the link runs for (set by it; else the one its first pass finds). A link that outlives its
        # account shares nothing for the next one, who has a link, and an uploader, of their own.
        self.owner: str | None = None

    def tick(self, now: float) -> None:
        """One pass over every local session, for the account the link is signed in to. Each choice is for the
        account the pass began with: once it signed out, or chat went off, the rest of the pass is dropped."""
        org = self.org
        if not org:
            return
        db = self._db_factory()
        try:
            account = _account(db, org)
            if account is None:
                return
            if self.owner is None:
                self.owner = account[1]
            if account[1] == self.owner:
                self._tick(db, org, now, account)
        finally:
            if self._db_factory is DB:      # a connection of its own (a test's factory may share one)
                db.conn.close()

    def _tick(self, db: DB, org: str, now: float, account: Account) -> None:
        holds = self._holds
        if holds is None:
            from brindle.daemon.holds import HOLDS as holds
        live = self._live(db)
        addresses: dict[str, str | None] = {}
        for root_id in live:
            if not _stands(db, account):
                return
            self._finish_ends.pop(root_id, None)     # running again: its next finish captures a new end
            try:
                self._step(db, org, root_id, now, addresses, holds, account)
            except Exception:  # noqa: BLE001 - one session's trouble never stops the others
                log.debug("brindle: a session's chat upload failed", exc_info=True)
        for (root_id,) in db.conn.execute("SELECT root_id FROM chat_sessions WHERE org=? AND conv!=''",
                                          (org,)).fetchall():
            if not _stands(db, account):
                return
            if root_id not in live:        # it ended (or paused): finished, until it is offered again
                try:
                    self.drain_log(db, root_id, account)
                except OSError:     # its transcript can't be read: nothing more is shared, the finish still goes
                    log.debug("brindle: a finishing session's transcript couldn't be read", exc_info=True)
                except Exception:  # noqa: BLE001 - the last events couldn't be queued: the offer stays open
                    # and the next tick tries again, before any finish, so no eligible event is lost.
                    log.debug("brindle: a finishing session's last log events weren't queued", exc_info=True)
                    continue
                try:
                    _finish_offer(db, root_id, now, account)
                except ValueError:
                    with db.tx() as c:
                        if _stands(db, account):
                            _save(c, root_id, conv="")
                self._followers.pop(root_id, None)
                self._finish_ends.pop(root_id, None)
                tell_session_changed(db, org, root_id)

    def _step(self, db: DB, org: str, root_id: str, now: float, addresses: dict, holds: Any,
              account: Account | None = None) -> None:
        account = account or _account(db, org)
        conv = _context(db, org, root_id, addresses, account)
        found = row(db, root_id)
        if not _stands(db, account):
            return
        if conv is None:
            if found and found["conv"]:
                _finish_offer(db, root_id, now, account)
                tell_session_changed(db, org, root_id)       # no longer offered
            return
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        # The address ``_context`` chose the channel for: the offer is recorded only while it still links it.
        if ws is not None and ws.repo_root not in addresses:
            addresses[ws.repo_root] = chat_cache.repo_address(ws.repo_root)
        address = (addresses.get(ws.repo_root) if ws else None) or ""
        if note_offered(db, root_id, org, conv, address=address, account=account):
            queue_status(db, root_id, "start", now, account=account)
            tell_session_changed(db, org, root_id)           # offered (again), with a tag that may not change
        elif not _stands(db, account):
            return      # refused as stale, not unchanged: the offer there now is another account's
        else:
            sent = (row(db, root_id) or {}).get("sent") or {}
            state, milestone = state_of(db, root_id), _milestone(db, root_id)
            if milestone != sent.get("milestone"):
                queue_status(db, root_id, "milestone", now, account=account)
            elif state != sent.get("state") or plan_of(db, root_id) != sent.get("plan"):
                # A plan shared after the session's start is named at the next pass (UC-17).
                queue_status(db, root_id, "state", now, account=account)
            elif now - float((row(db, root_id) or {}).get("status_at") or 0) >= RENEW_SECONDS:
                queue_status(db, root_id, "renew", now, account=account)
        settle_permissions(db, root_id, holds, account)
        self.upload_log(db, root_id, account=account)

    def drain_log(self, db: DB, root_id: str, account: Account | None = None) -> int:
        """At a session's finish: every event still to share, through the transcript's end as it stands now,
        in as many batches as that takes, so nothing written since the last tick is left behind. Each batch
        is checked as a tick's is: once the session is private or no longer offered, nothing more goes. A drain
        that failed is tried again up to the end it captured for the same offer, not to the transcript's end then."""
        found = row(db, root_id) or {}
        offer = (found.get("org"), found.get("conv"))
        pending = self._finish_ends.get(root_id)
        if pending is not None and pending[0] == offer:
            end = pending[1]
        else:
            end = _transcript_end(db, root_id)
            self._finish_ends[root_id] = (offer, end)
        queued = 0
        while True:
            before = int((row(db, root_id) or {}).get("log_seq") or 0)
            if before >= end:
                return queued
            queued += self.upload_log(db, root_id, until=end, account=account)
            if int((row(db, root_id) or {}).get("log_seq") or 0) <= before:     # refused or nothing read
                return queued

    def upload_log(self, db: DB, root_id: str, *, until: int | None = None, account: Account | None = None) -> int:
        """A native session's new transcript events, queued for its log; a terminal CLI's session has no
        structured log and uploads status only. ``until``: read no event past this seq. Nothing is queued,
        and the saved position stays, once ``account`` (when given) no longer stands. How many events were
        queued."""
        from brindle.daemon.routes_read import native_events_path
        from brindle.native import events as native_events
        from brindle.service.errors import ServiceError

        if not offered(db, root_id):
            return 0
        root = db.get_agent(root_id)
        if root is None or root.provider != "native":
            return 0
        try:
            path = native_events_path(db, root_id)
        except ServiceError:
            return 0
        if not path:
            return 0
        found = row(db, root_id) or {}
        since = int(found.get("log_seq") or 0)
        follower = self._followers.get(root_id)
        # A failed outbox transaction leaves the follower ahead of the saved position. Reopening
        # after privacy can leave it behind. In either case resume from the committed boundary.
        if follower is None or str(follower.path) != path or follower.seq != since:
            follower = self._followers[root_id] = native_events.Follower(path, since)
        if until is not None and since >= until:
            return 0
        events = follower.events(LOG_BATCH)
        cursor = follower.seq
        if until is not None and cursor > until:
            # Read past the end (a gap, or events appended since it was captured): those wait, and the follower
            # is read again from the saved position. Lines come in seq order, so nothing up to ``until`` is left.
            events = [e for e in events if e["seq"] <= until]
            cursor = until
            self._followers.pop(root_id, None)
        events = [e for e in events if e.get("type") != "delta"]
        if not events and cursor == since:
            return 0
        with _lock(root_id), db.tx() as c:
            # The batch was read before this lock: the person may have gone private (and reopened, moving the
            # saved position past what was written meanwhile) since. Such a batch is discarded, never saved
            # over the newer position; the follower is read again from the saved one.
            now = row(db, root_id) or {}
            if (not _stands(db, account) or not offered(db, root_id)
                    or int(now.get("log_seq") or 0) != since):
                self._followers.pop(root_id, None)
                return 0
            queued = _queue_events(db, root_id, events)
            _save(c, root_id, log_seq=cursor)
        if queued:
            _queued(root_id)
        return queued


# -- a3 ---------------------------------------------------------------------------------------------


# Which request a session works on: an agent mark on its root, until s2's chat_sessions row holds it
# (section 5.11 names the field ``request`` there). JSON {"request", "conv", "org", "preset", "seq", "sub"}:
# ``seq`` is the request's root message in ``conv`` (the one thread a restricted session may post in) and
# ``sub`` the owner who accepted it. A mark written before those two existed has neither.
REQUEST_MARK = "chat-request"
PRESET_MISSING = "its restricted preset is missing"


def record_request(db: DB, root_id: str, request: str, conv: str, org: str, preset: str | None,
                   seq: int | None = None, sub: str | None = None) -> None:
    db.set_mark(root_id, REQUEST_MARK, json.dumps({"request": request, "conv": conv, "org": org, "preset": preset,
                                                   "seq": seq, "sub": sub}))


def request_of(db: DB, root_id: str) -> dict[str, Any] | None:
    """The request session ``root_id`` works on ({"request", "conv", "org", "preset", "seq", "sub"}), or None."""
    raw = db.mark(root_id, REQUEST_MARK)
    try:
        got = json.loads(raw) if raw else None
    except ValueError:
        return None
    return got if isinstance(got, dict) and got.get("request") else None


def request_fields(db: DB, root_id: str, org: str, sub: str) -> dict[str, str]:
    """Only the accepting account may see the session's request and preset."""
    made = request_of(db, root_id)
    if not org or not sub or not made or (made.get("org"), made.get("sub")) != (org, sub):
        return {}
    return {key: made[key] for key in ("request", "preset") if made.get(key)}


def session_for_request(db: DB, org: str, sub: str, request: str) -> str | None:
    """The session (root agent id) that ``sub`` of ``org`` started for ``request`` on this machine, or None.
    The database can be shared by several accounts: only a mark naming all three is that person's, and a
    mark without an org or owner is nobody's."""
    for row in db.marks_of_kind(REQUEST_MARK):
        try:
            made = json.loads(row["value"])
            if (made.get("org"), made.get("sub"), made.get("request")) == (org, sub, request):
                return str(row["agent_id"])
        except (ValueError, AttributeError):
            continue
    return None


def stop_without_preset(db: DB, root_id: str) -> bool:
    """A session working on a request whose preset entry is missing from the permission store is
    stopped, ``fail`` is queued and its owner is told; nothing is written back (section 5.12). True
    when it stopped the session. A paused session is failed too, so no resume brings it back. The
    sweep and a resume are serialized by the session's resume lock and the state is read again
    inside it; the failed status, the queued ``fail`` and the ``stopped`` mark are committed together,
    so a failure part way leaves the session for the next pass to stop."""
    from brindle import agents, permissions

    with agents.resume_lock(root_id):
        made, root = request_of(db, root_id), db.get_agent(root_id)
        if (not made or not made.get("preset") or made.get("stopped") or root is None
                or root.status in ("done", "failed") or not permissions.session_preset_absent(root_id)):
            return False
        # The existing Stop (its work kept), then the root failed with the reason, which the Inbox shows.
        if root.status != "paused":
            agents.pause(db, root_id)
        with db.tx() as c:
            if (request_of(db, root_id) or {}).get("stopped"):     # another pass finished while this paused it
                return False
            conv = _queue_fail(db, made, PRESET_MISSING)
            c.execute("UPDATE agents SET status_since = CASE WHEN status = 'failed' THEN status_since ELSE ? END, "
                      "status = 'failed', failed_why = ? WHERE id = ?", (time.time(), FAILED_PRESET, root_id))
            # Once: a later sweep (which may find the failed root paused again) neither stops nor fails it twice.
            db.set_mark(root_id, REQUEST_MARK, json.dumps({**made, "stopped": True}))
        bus.publish_agent(db, "agent.status", root_id, status="failed")
    _wake_fail(made, conv)
    return True


def sweep_presets(db: DB) -> list[str]:
    """The daemon's sweep (cull.sweep, with or without a chat link): every request session whose preset
    entry is gone is stopped. One session's trouble never stops the others."""
    done: list[str] = []
    for row in db.marks_of_kind(REQUEST_MARK):
        root_id = str(row["agent_id"])
        try:
            if stop_without_preset(db, root_id):
                done.append(f"stopped session {root_id}: {PRESET_MISSING}")
        except Exception:  # noqa: BLE001
            log.exception("brindle: couldn't stop session %s whose preset is missing", root_id)
    return done


FAILED_PRESET = "preset"      # Agent.failed_why: service.inbox.FAILED says it to the person


def _queue_fail(db: DB, made: dict[str, Any], reason: str) -> str | None:
    """``fail`` for the request written to the outbox, to be sent when the link next can; the conversation
    to wake, or None when there is no one to send it for. One row per request: a repeat is the same row."""
    from brindle.pro import chat_link

    link = chat_link.active()
    org, conv = made.get("org"), str(made.get("conv") or "")
    # The accepting person, kept with the request: with no link signed in, or another account's, the row
    # waits in the outbox until that account's link next sends.
    owner = made.get("sub") or ((link.me or {}).get("sub") if link is not None and link.org == org else None)
    if not owner or not org:
        return None
    plan_outbox.queue_chat(db, owner, f"{org}/{conv}",
                           (f"fail-{made['request']}-preset", f"/requests/{made['request']}/act",
                            {"action": "fail", "expect": "working", "reason": reason}), kind="request")
    return conv


def _wake_fail(made: dict[str, Any], conv: str | None) -> None:
    from brindle.pro import chat_link

    link = chat_link.active()
    if conv is not None and link is not None and link.org == made.get("org"):
        link.wake(conv)
