"""This machine's connection to the Library's live relay for shared design docs.

The relay (pawdelta-web ``backend/pro_api/analysis_live.py``) holds one room
per shared design's draft. While a doc is open in the app here (the daemon's
local live socket, :mod:`brindle.daemon.routes_visuals`) or its replica holds
edits the relay has not acknowledged, the daemon keeps one relay connection
for it, signed in with the account's Library credentials. Over it:

- **Numbers.** The relay accepts a change only under a replica number it
  issued to this account in this doc ("writer" refusal otherwise). The
  replica (:mod:`brindle.plan_drafts`) writes under one, and each app window
  is lent one of its own (a ``{"peer": n}`` frame before the window's
  snapshot), so two writers never share a number. The session's supervisor
  writes under one registered for it with the ``supervisor`` mark
  (``plan_drafts.supervisor_peer``), so the draft credits its letters to it. Every number is claimed
  again on every join; new ones are registered at a join (two at most).
- **Outbox.** Everything the replica holds past ``live_docs.relay_version``
  (what the relay is known to hold) is unsent: it goes up as one batch at a
  time, and the version moves on with each ack. Since the replica is in
  SQLite, unsent edits outlive a dropped connection and a restart.
- **Remote changes** are merged into the replica and passed to the app's
  windows, and so, at a join, is whatever others wrote while this machine was
  away (the relay replays nothing). Lock and freeze states go to them as the
  app contract's ``{"state": {...}}`` (``app/src/api/client.ts``). A lock or
  freeze holds the outbox back until it ends; the relay says nothing when an
  author-offline lock lapses or a version is reopened over REST, so a held
  link checks (:meth:`DocLink.reconcile`): the lock's ``until``, or a join.
- **Re-typing.** A replica the relay cannot take as it is (seeded here before
  its first join, which would put the revision's text in twice, or under a
  number that is no longer this account's) is rebuilt: the relay's draft,
  with what changed here since the base re-typed onto it under the
  replica's number (:func:`plan_drafts.retype`), in one write transaction
  with reading the old one (:func:`plan_drafts.rebuild`). An app window's
  edit that arrives on the old replica after that is re-typed onto the new
  one, and windows are told to open the channel again (``RELOAD``). A batch
  the relay may have taken without its ack arriving is never re-typed by a
  sync onto a snapshot without it (``live_docs.sent_version``).
- **Stale offline edits.** After an author-offline lock lapsed (24 hours),
  the relay refuses the author's old replicas (``stale_offline``). In the
  write that drops the replica, each of their edits is kept in
  ``live_doc_offline`` with the live text it was made against; each is
  forgotten only once it stands on the plan's revision as a suggestion (or,
  for words only removed, a comment), filed now or at a later sweep. The
  replica starts again from the relay's draft under new numbers.
- **Closing.** Only an unclean drop mid-edit sets the author-offline lock,
  so once the last window closes and nothing is unsent the connection is
  closed cleanly (1000), and on the daemon's way out too.

The daemon starts the :class:`Manager` and stops it (``daemon/lifecycle.py``).
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import secrets
import sqlite3
import ssl
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from typing import Any, Protocol

from brindle import plan_drafts, sweep_timing
from brindle.crdt import CrdtError, SharedDoc, covers, merge_versions, update_version
from brindle.db import DB
from brindle.plan_drafts import matched, retype

log = logging.getLogger(__name__)

PING_EVERY = 30.0           # the relay's protocol: a daemon pings every 30 s
SWEEP_EVERY = 15.0          # how often docs with unsent edits are looked for
BACKOFF = (1.0, 2.0, 5.0, 15.0, 30.0)   # between connection attempts, in turn
_RECONNECT_TIMING = "live_docs_reconnect"
_reconnecting = ContextVar("live_docs_reconnecting", default=False)
MAX_CLAIMS = 8              # analysis_live.MAX_REPLICAS: numbers one connection may claim
MAX_REGISTER = 2            # analysis_live: "register" lists at most two marks
SPARE_WINDOWS = 1           # numbers kept free, so a window opened offline can still type
MAX_AWARENESS = 4000        # under the relay's 4096-character awareness state
DRAIN_FOR = 10.0            # seconds a Freeze waits for the edits typed before it to reach the relay
DRAIN_STEP = 0.1            # between looks
MARK = "person"             # whom a number writes for: the person (replica and windows) ...
SUPERVISOR = "supervisor"   # ... or the session's supervisor (plan_drafts.supervisor_peer)

CLOSE_CLEAN = 1000
RELOAD = 4205               # to the app: the live text here was replaced; open the channel again


class RelayError(RuntimeError):
    """The relay refused a join, or the connection broke."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class StaleSnapshot(RelayError):
    """A snapshot of the draft lacks changes already recorded as the relay's
    (it was read before them): it can't replace the replica."""


# -- what this machine keeps (sync; one DB connection, the manager's thread) ------------------------


def note_seed(db: DB, doc_id: str, sections: dict[str, str], version: bytes | None = None) -> None:
    """A replica was seeded here from the doc's revision before any join:
    keep that text (and the replica's ``version`` right after seeding) as
    the base its local edits are re-typed from."""
    with db.tx() as c:
        c.execute("INSERT INTO live_docs (doc_id, relay_version, seed, seed_version, updated_at)"
                  " VALUES (?, NULL, ?, ?, ?) ON CONFLICT(doc_id) DO NOTHING",
                  (doc_id, json.dumps(sections), version, time.time()))


def _link(db: DB | sqlite3.Connection, doc_id: str):
    c = db.conn if isinstance(db, DB) else db
    return c.execute("SELECT relay_version, seed, seed_version, sent_version FROM live_docs WHERE doc_id=?",
                     (doc_id,)).fetchone()


def _note_sent(c: sqlite3.Connection, doc_id: str, version: bytes | None) -> None:
    """The replica as it goes to the relay, which may hold it from now on whether or not its
    ack arrives (None: nothing sent from this replica is held there unknown to it)."""
    c.execute("UPDATE live_docs SET sent_version=? WHERE doc_id=?", (version, doc_id))


def _put_relay_version(c: sqlite3.Connection, doc_id: str, version: bytes) -> None:
    c.execute("INSERT INTO live_docs (doc_id, relay_version, seed, updated_at) VALUES (?, ?, NULL, ?)"
              " ON CONFLICT(doc_id) DO UPDATE SET relay_version=excluded.relay_version, seed=NULL,"
              " updated_at=excluded.updated_at", (doc_id, version, time.time()))


def _merge_relay_version(c: sqlite3.Connection, doc_id: str, version: bytes) -> None:
    """Add ``version`` to what the relay is known to hold. ``c`` holds the write lock, so
    what another holder recorded meanwhile is read here, not overwritten."""
    row = _link(c, doc_id)
    _put_relay_version(c, doc_id, merge_versions(row["relay_version"] if row else None, version))


def _peers(db: DB, doc_id: str) -> dict[int, str]:
    return {r["peer"]: r["role"] for r in db.conn.execute(
        "SELECT peer, role FROM live_doc_peers WHERE doc_id=? ORDER BY rowid", (doc_id,))}


def _forget_peers(db: DB, doc_id: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM live_doc_peers WHERE doc_id=?", (doc_id,))


def _replica(db: DB, doc_id: str) -> plan_drafts.DraftReplica | None:
    """The stored replica, never a new one."""
    if db.conn.execute("SELECT 1 FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone() is None:
        return None
    return plan_drafts.DraftReplica.open(db, doc_id)


def _base(replica: plan_drafts.DraftReplica | SharedDoc, row) -> dict[str, str] | None:
    """The text the relay last held of this replica, or None if unknown."""
    if row is not None and row["relay_version"] is not None:
        return replica.sections_at(row["relay_version"])
    if row is not None and row["seed"] is not None:
        return json.loads(row["seed"])
    return None


def _base_version(row) -> bytes | None:
    """The version :func:`_base` is the text of, when it is known."""
    if row is None:
        return None
    return row["relay_version"] if row["relay_version"] is not None else row["seed_version"]


def _library_review(doc_id: str) -> dict | None:
    """The design's review as the Library has it now (its sign-offs, each with
    the revision signed), for the author and a teammate alike: None when it
    can't be read (offline, signed out), and the version then says what this
    machine last knew."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import shared_docs as sd

    try:
        view = ad.api("GET", sd._path(doc_id))
    except Exception:  # noqa: BLE001 - unreachable or refused: the last known review stands
        log.debug("brindle: couldn't read the review of %s", doc_id, exc_info=True)
        return None
    return view if isinstance(view.get("sign_offs"), list) else None


def _frozen_version(db: DB, doc_id: str, frozen: Any, review: dict | None = None) -> dict | None:
    """The version out for sign-off, as the app's live contract has it
    (``LiveDocState.version``): its number, who wrote in it, who signed it,
    and its text as a Loro snapshot. The text is the relay's draft as this
    machine last knew the relay to hold it (a freeze is of that, and nothing
    typed here since reaches it); the sign-offs are the Library's review
    (``review``, read by :func:`_library_review`) for this version, else the
    plan's as last read from it (an author's own). Writers are the ones this
    machine can name from its own numbers: "you" (this account's replica and
    windows) and "the supervisor". The relay doesn't say which account each
    other number is (and the revision's own text is under one too), so
    nobody else is credited here."""
    if not frozen:
        return None
    from brindle import plan_ownership
    from brindle.pro import shared_docs as sd

    if review is not None:
        plan_id = sd.remember_live_review(db, doc_id, review)
    else:
        share = sd.live_share(db.conn, doc_id, sd.signed_in())
        plan_id = share["plan_id"] if share is not None else None
        review = json.loads(share["review"]) if share is not None and share["review"] else {}
    rev = frozen if isinstance(frozen, int) and not isinstance(frozen, bool) else review.get("rev")
    rev = rev if isinstance(rev, int) else 0
    versions = review.get("versions")
    number = None
    if plan_id is None or plan_ownership.library_numbered(db.conn, plan_id, versions):
        number = sd.approval_number(versions, rev)
    if number is None and plan_id is not None:
        version = db.conn.execute(
            "SELECT version FROM plan_versions WHERE plan_id=? AND library_rev=? ORDER BY version DESC LIMIT 1",
            (plan_id, rev)).fetchone()
        if version is not None:
            number = version["version"]
    replica = _replica(db, doc_id)
    sections: dict[str, str] = {}
    writers: list[str] = []
    if replica is not None:
        sections = _base(replica, _link(db, doc_id)) or replica.sections()
        ours = {replica.peer_id, *_peers(db, doc_id)}
        draft = db.conn.execute("SELECT supervisor_peer FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone()
        supervisor = draft["supervisor_peer"] if draft is not None else None
        seen: set[str] = set()
        for section in sections:
            for peer in replica.editors(section):
                who = "the supervisor" if peer is not None and peer == supervisor else "you" if peer in ours else None
                if who and who not in seen:
                    seen.add(who)
                    writers.append(who)
    sign_offs = [s for s in review.get("sign_offs") or []
                 if isinstance(s, dict) and isinstance(s.get("sub"), str) and s.get("rev") == rev]
    # The version this copy holds at that revision, by its own number: what a press here would act on.
    held = None if plan_id is None else db.conn.execute(
        "SELECT MAX(v.version) FROM plan_versions v LEFT JOIN plan_shares s ON s.plan_id=v.plan_id"
        " LEFT JOIN plan_share_revs m ON m.plan_id=v.plan_id AND m.doc_id=s.doc_id AND m.local_rev=v.rev"
        # Or the share's head: the same local text, frozen as a new revision, which a numbered link doesn't follow.
        " WHERE v.plan_id=? AND (v.library_rev=? OR m.remote_rev=? OR (s.remote_rev=? AND s.local_rev=v.rev))",
        (plan_id, rev, rev, rev)).fetchone()[0]
    return {"id": rev, "approvalNumber": number, "localVersion": held, "writers": writers, "signOffs": [s["sub"] for s in sign_offs],
            "optionalSignOffs": [s["sub"] for s in sign_offs if s.get("optional") is True],
            "snapshot": _b64(SharedDoc.new(sections).export_snapshot())}


def unsent(db: DB, doc_id: str) -> bool:
    """Whether the replica holds edits the relay has not acknowledged."""
    replica, row = _replica(db, doc_id), _link(db, doc_id)
    if replica is None or row is None:
        return False
    if row["relay_version"] is None:
        return row["seed"] is not None and replica.sections() != json.loads(row["seed"])
    return not replica.holds(row["relay_version"])


@sweep_timing.timed("live_docs_unsent")
def docs_with_unsent(db: DB) -> list[str]:
    return [r["doc_id"] for r in db.conn.execute("SELECT doc_id FROM live_docs ORDER BY doc_id")
            if unsent(db, r["doc_id"])]


def _standing(c: sqlite3.Connection, doc_id: str) -> tuple:
    """Which replica is stored, the supervisor's number in it, what the relay
    is known to hold of it, and what it was last sent (each None without one)."""
    draft = c.execute("SELECT created_at, supervisor_peer FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone()
    link = _link(c, doc_id)
    return (*(draft or (None, None)), *((link["relay_version"], link["sent_version"]) if link else (None, None)))


def _replaced(db: DB, doc_id: str, made: float | None) -> bool:
    """Whether the replica ``made`` names (DraftReplica.made) has been rebuilt or retired since,
    so that an answer asked for on it is of an earlier generation and is not taken. None: the
    answer was asked for with no replica here, and names none."""
    if made is None:
        return False
    row = db.conn.execute("SELECT created_at FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone()
    return row is None or row["created_at"] != made


def _take_in(c: sqlite3.Connection, replica: plan_drafts.DraftReplica, data: bytes) -> bool:
    """``data``, which the relay holds, into ``replica`` and into what the relay is known to hold
    of it, in the caller's one write: a rebuild between the two would re-type the relay's own
    letters as edits made here. What still waits on changes not received isn't in the replica,
    so it is not recorded until it is. Returns whether ``data`` is in."""
    waited = [r["data"] for r in c.execute(
        "SELECT data FROM plan_draft_pending WHERE doc_id=? ORDER BY n", (replica.doc_id,))]
    waiting = replica._stage(c, lambda d: d.import_updates(data), incoming=data)[3]
    for got in (*waited, data):
        if got not in waiting:
            _merge_relay_version(c, replica.doc_id, update_version(got))
    return data not in waiting


def _rebuild(db: DB, doc_id: str, snapshot: bytes, peer: int | None, carry: bool,
             supervisor: int | None = None, *, expected: tuple | None = None,
             since_made: float | None = None) -> plan_drafts.DraftReplica:
    """The replica becomes the relay's draft, written under ``peer`` (None:
    a reader's, which writes nothing) and the supervisor's under
    ``supervisor``; with ``carry``, what changed here since the base re-typed
    onto it. One write transaction from reading the old replica to storing
    the new one and the relay's version with it, so an edit another holder
    commits meanwhile lands before (and is carried) or after (and is
    re-typed onto the new replica: DraftReplica.apply_remote). ``expected``:
    the :func:`_standing` the caller chose to rebuild from; DraftGone if a
    join or another sync has changed it since. StaleSnapshot if the relay is
    recorded as holding what ``snapshot`` lacks: replacing the replica with it
    would drop that. ``since_made``: the replica ``snapshot`` was asked for on
    (:func:`_replaced`); StaleSnapshot if it is no longer the one here."""
    def make(c: sqlite3.Connection, current: SharedDoc | None) -> SharedDoc:
        if _replaced(db, doc_id, since_made):
            raise StaleSnapshot(f"the draft replica of {doc_id} was replaced while a snapshot came in", "stale")
        if expected is not None and _standing(c, doc_id) != expected:
            raise plan_drafts.DraftGone(f"the draft replica of {doc_id} changed while a snapshot came in")
        head = _link(c, doc_id)
        if current is not None and head is not None and head["relay_version"] is not None \
                and not covers(update_version(snapshot), head["relay_version"]):
            raise StaleSnapshot(f"the snapshot of {doc_id} is older than what the relay holds", "stale")
        doc = SharedDoc.load(snapshot)
        if peer is not None:
            # The number's earlier changes are the relay's, all in the snapshot: only now may it write.
            doc.set_peer_id(peer)
        if carry and current is not None:
            link = _link(c, doc_id)
            base, since = _base(current, link), _base_version(link)
            ours = current.sections()
            spans, held = None, update_version(snapshot)
            if link is None and any(current.sections_at(held).values()):
                since = held    # made from the relay's draft by an earlier brindle, which kept no record of it
            if since is not None:
                # What the snapshot holds of this replica's changes isn't unsent, even if its ack never came.
                since = merge_versions(since, held)
                # The changes since, letter by letter (which letters were typed and which removed),
                # never a guess from how the texts look: an untouched letter is never re-typed.
                base = current.sections_at(since)
                then, now = current.letters(since), current.letters()
                spans = {s: matched(then.get(s, []), now.get(s, [])) for s in set(base) | set(ours)}
            # What the supervisor typed or deleted (under its relay number, or one it chose before
            # it had one) is re-typed under its relay number; the rest under the person's.
            row = c.execute("SELECT supervisor_peer FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone()
            theirs = {n for n in (row["supervisor_peer"] if row else None, supervisor) if n is not None}
            writers = deleters = None
            if supervisor is not None and theirs:
                writers = {s: [supervisor if e in theirs else doc.peer_id for e in current.editors(s)]
                           for s in ours}
                if since is not None:
                    deleters = {s: [supervisor if e in theirs else doc.peer_id for e in who]
                                for s, who in current.deleters_since(since).items()}
            retype(doc, doc.sections() if base is None else base, ours, writers, deleters, spans)
        _put_relay_version(c, doc_id, update_version(snapshot))
        _note_sent(c, doc_id, None)     # the new replica has sent nothing
        return doc

    return plan_drafts.rebuild(db, doc_id, make, supervisor=supervisor)


def _record_numbers(db: DB, doc_id: str, issued: list[int], claimed: list[int], marks: list[str]) -> None:
    """The numbers a join issued, by role (``marks``: what it asked for, all
    for one mark, so each new number's role is known)."""
    fresh = [n for n in issued if n not in claimed]
    roles = _peers(db, doc_id)
    with db.tx() as c:
        for n in fresh:
            role = ("supervisor" if marks and marks[0] == SUPERVISOR
                    else "window" if "replica" in roles.values() else "replica")
            roles[n] = role
            c.execute("INSERT OR IGNORE INTO live_doc_peers (doc_id, peer, role) VALUES (?, ?, ?)", (doc_id, n, role))


def _take_state(db: DB, doc_id: str, snapshot: bytes, issued: list[int], claimed: list[int],
                rebase: bool, marks: list[str], made: float | None = None) -> tuple[bool, bytes | None]:
    """A join's answer: record the numbers it issued (:func:`_record_numbers`),
    then bring the replica up to the relay's draft, with the supervisor
    writing under its own relay number. Returns whether the replica was
    replaced (app windows on it must load it again) and, if not, the draft
    as it is now, for what the windows lack of it (the relay sends nobody
    what it accepted while this machine was away). ``made``: the replica here
    when the join was sent; StaleSnapshot if it has been replaced since."""
    if _replaced(db, doc_id, made):
        raise StaleSnapshot(f"the draft replica of {doc_id} was replaced while joining", "stale")
    _record_numbers(db, doc_id, issued, claimed, marks)
    roles = _peers(db, doc_id)
    mine = next((n for n, r in roles.items() if r == "replica"), None)   # None: a reader, nothing to send
    theirs = next((n for n, r in roles.items() if r == "supervisor"), None)
    replica, row = _replica(db, doc_id), _link(db, doc_id)
    if replica is None:
        # The first text here (a teammate's window waits on it, holding nothing): windows load it.
        _rebuild(db, doc_id, snapshot, mine, carry=False, supervisor=theirs, since_made=made)
        return True, None
    stored = db.conn.execute("SELECT supervisor_peer FROM plan_drafts WHERE doc_id=?", (doc_id,)).fetchone()
    # A supervisor that wrote under an id of its own: its letters are re-typed under its relay number.
    other_supervisor = theirs is not None and stored["supervisor_peer"] not in (None, theirs)
    merged = False
    if not (rebase or row is None or row["relay_version"] is None or (mine is not None and replica.peer_id != mine)
            or other_supervisor):
        try:
            with db.tx() as c:
                if _replaced(db, doc_id, made):
                    raise StaleSnapshot(f"the draft replica of {doc_id} was replaced while joining", "stale")
                replica = _replica(db, doc_id)
                # False: compacted past what this replica holds
                merged = replica is not None and _take_in(c, replica, snapshot)
                if merged and theirs is not None:
                    # From now on the supervisor writes under the number the relay issued it. Whatever it
                    # wrote before under one of its own goes as unsent edits, refused and re-typed once.
                    c.execute("UPDATE plan_drafts SET supervisor_peer=? WHERE doc_id=?", (theirs, doc_id))
        except CrdtError:       # unreadable on it
            merged = False
    if not merged:
        _rebuild(db, doc_id, snapshot, mine, carry=mine is not None, supervisor=theirs, since_made=made)
        return True, None
    # All of it, not what this join added: a Library sync (refresh_draft) can have brought the rest in
    # while the link was down, which told the windows nothing. What a window holds already is a no-op there.
    return False, _replica(db, doc_id).export_bootstrap()[0]


def _join_numbers(db: DB, doc_id: str, in_use: set[int], wanted_windows: int,
                  reader: bool) -> tuple[list[int], list[str]]:
    """The numbers to claim and the marks to register new ones for: the
    replica's first, then the supervisor's, then windows', never two marks in
    one join (its answer lists numbers without saying which mark each is)."""
    if reader:
        return [], []
    roles = _peers(db, doc_id)
    replica = [n for n, r in roles.items() if r == "replica"]
    supervisor = [n for n, r in roles.items() if r == "supervisor"]
    windows = sorted((n for n, r in roles.items() if r == "window"), key=lambda n: n not in in_use)
    claims = (replica + supervisor + windows)[:MAX_CLAIMS]
    room = MAX_CLAIMS - len(claims)
    free = sum(1 for n in windows if n in claims and n not in in_use)
    windows_short = max(0, wanted_windows + SPARE_WINDOWS - free)
    if not replica:
        return claims, [MARK] * min(1 + windows_short, MAX_REGISTER, room)
    if not supervisor:
        return claims, [SUPERVISOR] * min(1, room)
    return claims, [MARK] * min(windows_short, MAX_REGISTER, room)


def _made(db: DB, doc_id: str) -> float | None:
    replica = _replica(db, doc_id)
    return None if replica is None else replica.made


def _missing_supervisor(db: DB, doc_id: str) -> bool:
    return "supervisor" not in _peers(db, doc_id).values()


def _next_batch(db: DB, doc_id: str, joined: float | None = None) -> tuple[bytes, bytes, float] | bool | None:
    """The unsent changes, the version the relay holds once it took them, and
    which replica they are from. The version is
    recorded as sent in the same write, before they go, so no sync re-types
    them in between (:func:`refresh_draft`). False: the replica the connection
    joined on (``joined``) was replaced, so what is here now goes after another
    join, which registers its number."""
    with db.tx() as c:
        if _replaced(db, doc_id, joined):
            return False
        replica, row = _replica(db, doc_id), _link(c, doc_id)
        if replica is None or row is None or row["relay_version"] is None or replica.holds(row["relay_version"]):
            return None
        version = replica.version()
        _note_sent(c, doc_id, version)
        return replica.export_updates(row["relay_version"]), version, replica.made


def _not_taken(db: DB, doc_id: str, made: float | None = None) -> None:
    """The relay refused the last batch: it holds nothing of it."""
    with db.tx() as c:
        if not _replaced(db, doc_id, made):
            _note_sent(c, doc_id, None)


def _acked(db: DB, doc_id: str, version: bytes, made: float | None = None) -> bool:
    """The relay holds ``version`` of the replica ``made``. False: that replica was replaced."""
    with db.tx() as c:
        if _replaced(db, doc_id, made):
            return False
        _merge_relay_version(c, doc_id, version)
    return True


def refresh_draft(db: DB, doc_id: str, snapshot: bytes, made: float | None = None) -> bool:
    """Bring this machine's replica up to the Library's ``snapshot`` of the
    draft, read outside a join, and make the first one from it. What the
    Library holds is recorded in the same write, so an edit made here is
    unsent (it enters the outbox, and nothing is frozen without it) even if
    this machine never joined the relay. Edits not sent yet are kept, each
    under its own writer. A snapshot that can only replace the replica, and
    was read before the Library held what was last sent from here, is left
    out: re-typed, that would be there twice once the Library has it. The
    next sync, or the next join, brings the draft in. ``made``: the replica
    here when the snapshot was asked for; it is left out if that one has been
    replaced or retired since. Returns whether the text here changed."""
    while True:
        with db.tx() as c:
            if _replaced(db, doc_id, made):
                return False
            standing, row, replica = _standing(c, doc_id), _link(c, doc_id), _replica(db, doc_id)
            before = None if replica is None else replica.sections()
            # Seeded here from the same words under other ids: importing would put them in twice.
            seeded = row is not None and row["relay_version"] is None
            if replica is not None and not seeded:
                held = replica.version()
                try:
                    fits = replica._doc.import_updates(snapshot)    # on this holder's copy: nothing is stored
                except CrdtError:       # compacted here, and it holds a change built on what that left out
                    fits = False
                if fits:
                    if not replica.holds(held):     # else nothing new: other holders' edits still stand
                        replica._stage(c, lambda d: d.import_updates(snapshot), incoming=snapshot)
                    _put_relay_version(c, doc_id, merge_versions(row["relay_version"] if row is not None else None,
                                                                 update_version(snapshot)))
                    return replica.sections() != before
                if row is not None and row["sent_version"] is not None \
                        and not covers(update_version(snapshot), row["sent_version"]):
                    return False
        # No replica, a seeded one, or one that can't take the snapshot in (either is compacted past what
        # the other needs): the snapshot, with what changed here re-typed onto it. Under a number of its
        # own, which no window or batch on the old replica has used: the next join re-types it under the
        # relay's and has the windows load it.
        peer = plan_drafts._fresh_peer(SharedDoc.load(snapshot), taken=standing[1])
        try:
            return _rebuild(db, doc_id, snapshot, peer, carry=True, supervisor=standing[1],
                            expected=standing).sections() != before
        except plan_drafts.DraftGone:
            continue        # a join or another sync got there first: look again
        except StaleSnapshot:
            return False    # read before changes already held here: the next sync brings the draft in


def _remote(db: DB, doc_id: str, batch: bytes, made: float | None = None) -> bool:
    """Another writer's batch, which the relay holds: into the replica. False:
    the replica the connection joined on (``made``) was replaced."""
    with db.tx() as c:
        if _replaced(db, doc_id, made):
            return False
        replica, row = _replica(db, doc_id), _link(c, doc_id)
        if replica is not None and row is not None:
            _take_in(c, replica, batch)
    return True


def _hold_offline(db: DB, doc_id: str, made: float | None = None) -> int:
    """The relay refused this replica's unsent edits as stale (typed offline
    under numbers retired when the author-offline lock lapsed). In one write:
    keep each edit, with the live text it was made against, in
    ``live_doc_offline``, and drop the replica and its numbers, so the next
    join starts again from the relay's draft. Returns how many were kept."""
    kept = 0
    with db.tx() as c:
        if _replaced(db, doc_id, made):
            return 0        # the edits the relay refused went with that replica
        got = plan_drafts._read(c, doc_id)
        base = _base(got[1], _link(c, doc_id)) if got is not None else None
        if got is not None and base is not None:
            ours = got[1].sections()
            for section in sorted(set(base) | set(ours)):
                was, mine = base.get(section, ""), ours.get(section, "")
                for i1, i2, j1, j2 in (plan_drafts.hunks(was, mine) if was != mine else []):
                    c.execute("INSERT INTO live_doc_offline (doc_id, section, base, start, before, after, key)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?)", (doc_id, section, was, i1, was[i1:i2], mine[j1:j2],
                                                                f"live-offline:{secrets.token_hex(12)}"))
                    kept += 1
        for table in ("live_docs", "live_doc_peers", "plan_drafts"):
            c.execute(f"DELETE FROM {table} WHERE doc_id=?", (doc_id,))
    return kept


OFFLINE = "Typed offline while the author's lock had lapsed."
PART = 1900     # of an offline edit's text, per comment or reply (under visuals.MAX_NOTE)


def _origin(db: DB, origin: str) -> int | None:
    row = db.conn.execute("SELECT id FROM plan_threads WHERE origin=?", (origin,)).fetchone()
    return None if row is None else row["id"]


def _filing_key(db: DB, plan_id: str, key: str) -> str:
    """The origin an offline edit is filed under on ``plan_id``: its own key, unless
    a thread under that key is another plan's (filed, whole or in part, on a copy
    since retained, before the document was imported again). Then the edit is filed
    afresh under a key of this plan's, the same at every pass, and that copy's
    history stays as it is."""
    row = db.conn.execute("SELECT plan_id FROM plan_threads WHERE origin=?", (key,)).fetchone()
    return key if row is None or row["plan_id"] == plan_id else f"{key}@{plan_id}"


def _recovery_text(edit) -> str:
    """The whole of an offline edit as a note says it."""
    text = f"{OFFLINE} It changed {edit['section']} in the live draft, and has no place in this revision as it is."
    if edit["before"]:
        text += f"\n\nIt replaced:\n\n{edit['before']}"
    return text + (f"\n\nIt wrote:\n\n{edit['after']}" if edit["after"] else "\n\n(It wrote nothing in its place.)")


def _parts(edit) -> list[str]:
    """:func:`_recovery_text` in parts a comment or reply each holds; «» keep
    the edges of each part's slice from being trimmed. Each part alone is
    scanned for secrets as it is written, so the whole is scanned first
    (:func:`_file_one`): a secret split across two parts passes neither."""
    text = _recovery_text(edit)
    chunks = [text[i:i + PART] for i in range(0, len(text), PART)]
    return [f"({i}/{len(chunks)}) «{chunk}»" for i, chunk in enumerate(chunks, 1)]


def _file_one(db: DB, plan_id: str, edit) -> None:
    """One offline edit onto the plan's revision as it is now, as the thread
    whose ``origin`` is the edit's ``key`` (written in that thread's own
    insert). If that thread exists, a crash came after it was made: it is the
    edit, whatever the revision has become since, and nothing is made again.

    - where the words it replaced (or removed) still stand there, a suggestion
      replacing them with its words (none, for a deletion);
    - else, if it wrote words, a suggestion inserting them where they would go,
      its note saying what they replaced in the live draft;
    - else, or when that would not fit a suggestion (it only removed words the
      revision doesn't have, its section is gone, a quote or note past its
      limit), its whole text as a comment and replies to it, on its section if
      the revision still has it, else on the overview or the first part it has.

    Raises ServiceError when the plan won't take it now."""
    from brindle import plan_docs, plans, visuals
    from brindle.service.errors import ServiceError

    key, section, before, after = _filing_key(db, plan_id, edit["key"]), edit["section"], edit["before"], edit["after"]
    head = _origin(db, key)
    p = plan_docs._plan(db, plan_id)
    if head is None:
        # What suggest checks against: the live draft's text if this machine holds one, else the revision.
        body = plan_docs._body(plan_docs.current(db, p), section)
        if body is not None:
            at, _ = plan_drafts.mapping(edit["base"], body)
            start, end = at(edit["start"]), at(edit["start"] + len(before))
            if before and body[start:end] == before and len(before) <= plan_docs.MAX_QUOTE:
                plan_docs.suggest(db, plan_id, p["rev"], section, start, before, after, OFFLINE, origin=key)
                return
            note = f"{OFFLINE} In the live draft it replaced “{before}”." if before else OFFLINE
            if after and len(note) <= PART:
                plan_docs.suggest(db, plan_id, p["rev"], section, start, "", after, note, origin=key)
                return
    elif db.conn.execute("SELECT kind FROM plan_threads WHERE id=?", (head,)).fetchone()["kind"] == "suggestion":
        return
    # The whole text, before any part of it is written (a resumed filing too): a
    # secret across a part boundary would pass each part's own scan.
    visuals._refuse_secrets([("an edit typed offline", _recovery_text(edit))])
    parts = _parts(edit)
    if head is None:
        places = plans.anchors(p)
        on = next((s for s in (section, plans.LEDE, *places) if s in places), None)
        if on is None:
            raise ServiceError("invalid", "this revision has nothing to note an offline edit on", 409)
        head = plan_docs.comment(db, plan_id, p["rev"], {"kind": "section", "section": on}, parts[0], origin=key)
    for i, part in enumerate(parts[1:], 2):
        if _origin(db, f"{key}#{i}") is None:
            plan_docs.comment(db, plan_id, parent=head, text=part, origin=f"{key}#{i}")


def _forget_offline(db: DB, n: int) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM live_doc_offline WHERE n=?", (n,))


@sweep_timing.timed("live_docs_file_offline")
def _file_offline(db: DB, doc_id: str) -> int:
    """File the edits ``live_doc_offline`` keeps for ``doc_id`` onto its plan;
    each is forgotten only once all of it stands there. One that can't be
    filed now (the plan is approved, a secret in it, ...) stays for the next
    pass. Returns how many are left."""
    from brindle.pro.shared_docs import live_share, signed_in
    from brindle.service.errors import ServiceError

    share = live_share(db.conn, doc_id, signed_in())
    edits = db.conn.execute("SELECT * FROM live_doc_offline WHERE doc_id=? ORDER BY n", (doc_id,)).fetchall()
    if share is None:
        return len(edits)
    left = 0
    for edit in edits:
        try:
            _file_one(db, share["plan_id"], edit)
        except ServiceError as e:
            left += 1
            log.warning("brindle: an edit to %s typed offline isn't on the plan yet: %s", doc_id, e)
            continue
        _forget_offline(db, edit["n"])
    return left


@sweep_timing.timed("live_docs_offline")
def docs_with_offline(db: DB) -> list[str]:
    return [r["doc_id"] for r in db.conn.execute("SELECT DISTINCT doc_id FROM live_doc_offline ORDER BY doc_id")]


# -- the relay connection ------------------------------------------------------------------------


class Connection(Protocol):
    """One relay socket: JSON text frames each way."""

    async def send(self, text: str) -> None: ...
    async def recv(self) -> str | None: ...     # None once it closed
    async def close(self, code: int) -> None: ...


class Transport(Protocol):
    async def connect(self, doc_id: str) -> Connection: ...


class Sink(Protocol):
    """An app window's local socket (routes_visuals.visual_live)."""

    async def send(self, frame: dict) -> None: ...
    async def close(self, code: int) -> None: ...


@dataclass(eq=False)
class Lease:
    """An app window on a doc and the number it writes under (None: read only
    until one is free; ``Manager.open_window`` returns None, not a Lease, when
    the relay isn't in use here at all)."""
    doc_id: str
    sink: Sink
    peer: int | None = None
    made: float | None = None       # which replica the window was sent (DraftReplica.made), once it was


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any) -> bytes:
    if not isinstance(value, str):
        raise ValueError("expected base64")
    return base64.b64decode(value, validate=True)


@contextmanager
def _reconnect_work():
    """Label synchronous work across awaits without charging the waits."""
    token = _reconnecting.set(True)
    try:
        yield
    finally:
        _reconnecting.reset(token)


@dataclass(eq=False)
class DocLink:
    """One doc's relay connection, and the app windows open on it."""
    manager: Manager
    doc_id: str
    windows: list[Lease] = field(default_factory=list)
    conn: Connection | None = None
    author: str = ""
    frozen: Any = None
    version: dict | None = None     # the frozen version as windows are told it (_frozen_version)
    author_offline: Any = None
    blocked: bool = False       # a lock or freeze holds the outbox back
    made: float | None = None   # the replica the connection joined on (DraftReplica.made)
    freezing: bool = False      # a Freeze or Reopen is being asked of the Library: hold the outbox (only it clears this)
    freeze_lock: asyncio.Lock = field(default_factory=asyncio.Lock)    # one Freeze or Reopen at a time
    reader: bool = False        # this account can't write in the doc
    rebase: bool = False        # the next join rebuilds the replica from the relay's draft
    claimed: list[int] = field(default_factory=list)
    inflight: dict[int, tuple[bytes, float]] = field(default_factory=dict)
    task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def wanted(self) -> bool:
        return bool(self.windows) or bool(self.inflight) or self._unsent

    _unsent: bool = False
    _reconciled: float = 0.0     # when a blocked outbox was last checked (manager.clock)
    _reads: int = 0              # frozen-version reads asked for (note_version): only the latest is kept

    # -- the app's side

    def state_frame(self) -> dict:
        lock = "sign_off" if self.frozen else "author_offline" if self.author_offline else None
        return {"state": {"author": self.author, "lock": lock, "version": self.version if self.frozen else None}}

    async def _note_frozen(self) -> None:
        from brindle.pro.shared_docs import remember_live_state

        await self.manager.work(remember_live_state, self.doc_id, self.frozen, self.author, self.manager.clock())

    async def note_version(self) -> bool:
        """Read the frozen version again: its text from the replica, its
        sign-offs from the Library (off the event loop). Reads can overlap (two
        windows' refreshes, a join's): only the latest one asked for is kept,
        and only for the version still frozen, so an older answer that arrives
        last never takes back a sign-off a newer one showed. True when this
        read is the one kept."""
        self._reads += 1
        mine, frozen = self._reads, self.frozen
        if not frozen:
            self.version = None
            return True
        review = await asyncio.to_thread(self.manager.review, self.doc_id)
        version = await self.manager.work(_frozen_version, self.doc_id, frozen, review)
        if mine != self._reads or self.frozen != frozen:
            return False        # a later read, or another lock, has the say
        self.version = version
        return True

    async def refresh(self) -> None:
        """A window says the review changed (its person signed off): read the
        version again and tell every window here (unless a later read will)."""
        if self.frozen and await self.note_version():
            await self._to_windows(self.state_frame())

    async def _to_windows(self, frame: dict, skip: Lease | None = None) -> None:
        for w in tuple(self.windows):
            if w is skip:
                continue
            try:
                await w.sink.send(frame)
            except Exception:  # noqa: BLE001 - a window that went away is dropped when its socket ends
                log.debug("brindle: a live window didn't take a frame", exc_info=True)

    async def _reload_windows(self, windows: list[Lease] | None = None) -> None:
        for w in tuple(self.windows) if windows is None else windows:
            try:
                await w.sink.close(RELOAD)
            except Exception:  # noqa: BLE001
                log.debug("brindle: a live window didn't close", exc_info=True)

    async def _lend_numbers(self, quiet: Lease | None = None) -> None:
        """Give windows still without a number a free one, and tell them
        (``quiet``: the window being opened, told by its socket itself)."""
        roles = await self.manager.work(_peers, self.doc_id)
        used = {w.peer for w in self.windows}
        free = [n for n, r in roles.items() if r == "window" and n not in used and n in self.claimed]
        for w in self.windows:
            if w.peer is None and free:
                w.peer = free.pop(0)
                if w is not quiet:
                    await w.sink.send({"peer": str(w.peer)})

    # -- the relay's side

    async def _send(self, frame: dict) -> None:
        if self.conn is None:
            raise RelayError("not connected")
        await self.conn.send(json.dumps(frame, separators=(",", ":")))

    async def connect(self) -> None:
        """Join the doc's room: claim this account's numbers, register what
        is missing, bring the replica up to the relay's draft, then send the outbox."""
        with _reconnect_work():
            async with self.lock:
                # Register the supervisor's number in a second join, before taking the draft.
                later = not self.reader and await self.manager.work(_missing_supervisor, self.doc_id)
                await self._join(take=not later)
                if later and self.conn is not None:
                    await self.close()
                    await self._join()
            await self.flush()

    async def _join(self, take: bool = True) -> None:
        in_use = {w.peer for w in self.windows if w.peer is not None}
        waiting = sum(1 for w in self.windows if w.peer is None)
        claims, marks = await self.manager.work(_join_numbers, self.doc_id, in_use, waiting, self.reader)
        asked_on = await self.manager.work(_made, self.doc_id)
        conn = await self.manager.transport.connect(self.doc_id)
        self.conn, self.inflight = conn, {}
        try:
            await self._send({"type": "join", "replicas": claims, "register": marks, "open": not self.reader})
            text = await conn.recv()
        except BaseException:
            self.conn = None
            await conn.close(CLOSE_CLEAN)
            raise
        said = _parse(text) if text is not None else {"type": "error", "error": "closed"}
        if said.get("type") != "state":
            self.conn = None
            await conn.close(CLOSE_CLEAN)
            error = said.get("error") if isinstance(said.get("error"), str) else "refused"
            if error == "writer":       # a number is no longer this account's: start again under new ones
                await self.manager.work(_forget_peers, self.doc_id)
                self.rebase = True
            elif error == "forbidden" and not self.reader:
                self.reader = True      # may read the draft, not write in it
            raise RelayError(f"the relay refused to join {self.doc_id}: {error}", error)
        self.claimed = [int(n) for n in said.get("replicas") or []]
        self.author, self.frozen = said.get("author") or "", said.get("frozen")
        self.author_offline = said.get("author_offline")
        self.blocked = bool(self.frozen)
        await self._note_frozen()
        if not take:
            await self.manager.work(_record_numbers, self.doc_id, self.claimed, claims, marks)
            return
        try:
            replaced, draft = await self.manager.work(_take_state, self.doc_id, _unb64(said.get("snapshot")),
                                                      self.claimed, claims, self.rebase, marks, asked_on)
        except StaleSnapshot:
            await self.close()      # the draft moved on while the join's answer came in: join again
            raise
        self.rebase = False
        self.made = await self.manager.work(_made, self.doc_id)
        await self.note_version()
        if replaced:
            await self._reload_windows()
        else:
            await self._to_windows({"update": _b64(draft)})     # with what others wrote while this machine was away
            await self._to_windows(self.state_frame())
            await self._lend_numbers()

    async def reconcile(self) -> None:
        """While a lock or a freeze holds the outbox back, find out whether it
        still does: the relay tells nobody when an author-offline lock lapses
        or a frozen version is reopened (a REST call). A lapsed lock is read
        from its ``until``; a freeze, from a join's state (the connection is
        closed cleanly and joined again)."""
        if not self.blocked:
            return
        if self.frozen:
            if self.conn is not None:
                await self.close()
                await self.connect()
            return
        until = (self.author_offline or {}).get("until")
        if not isinstance(until, (int, float)) or self.manager.clock() >= until:
            self.author_offline, self.blocked = None, False
            await self._to_windows(self.state_frame())
            await self.flush()

    async def flush(self) -> None:
        """Send the next batch of the outbox, if nothing is in flight."""
        async with self.lock:
            if self.conn is None or self.inflight or self.blocked or self.freezing or self.reader:
                self._unsent = await self.manager.work(unsent, self.doc_id)
                return
            batch = await self.manager.work(_next_batch, self.doc_id, self.made)
            self._unsent = batch is not None
            if batch is False:
                await self.close()
                return
            if batch is None:
                return
            n = next(self._ids)
            self.inflight[n] = batch[1:]
            await self._send({"type": "update", "id": n, "batch": _b64(batch[0])})

    async def handle(self, text: str) -> None:
        """One frame from the relay."""
        said = _parse(text)
        kind = said.get("type")
        if kind == "ack":
            async with self.lock:
                sent = self.inflight.pop(said.get("id"), None)
                current = sent is None or await self.manager.work(_acked, self.doc_id, *sent)
            if not current:
                await self.close()      # join again, on the replica there is now
                return
            await self.flush()
        elif kind == "update":
            batch = _unb64(said.get("batch"))
            try:
                async with self.lock:
                    current = await self.manager.work(_remote, self.doc_id, batch, self.made)
                if not current:
                    await self.close()
                    return
            except CrdtError as e:
                # Built on history this machine's compacted replica left out: join again, from the relay's draft.
                log.info("brindle: the live draft of %s is read again: %s", self.doc_id, e)
                self.rebase = True
                await self.close()
                return
            await self._to_windows({"update": said["batch"]})
        elif kind == "refused":
            await self._refused(said)
        elif kind == "lock":
            self.author_offline = said.get("author_offline")
            if self.author_offline is None and not self.frozen:
                self.blocked = False
            await self._to_windows(self.state_frame())
            await self.flush()
        elif kind == "awareness":
            state = said.get("state")
            if isinstance(state, dict) and isinstance(state.get("section"), str) \
                    and isinstance(state.get("awareness"), str):
                await self._to_windows({"section": state["section"], "awareness": state["awareness"]})
        elif kind == "error":
            log.warning("brindle: the live relay said %s on %s", said.get("error"), self.doc_id)

    async def _refused(self, said: dict) -> None:
        error = said.get("error")
        made = self.made
        async with self.lock:
            sent = self.inflight.pop(said.get("id"), None)
            if sent is not None:
                made = sent[1]
                await self.manager.work(_not_taken, self.doc_id, made)
        if error == "stale_offline":
            kept = await self.manager.work(_hold_offline, self.doc_id, made)
            left = await self.manager.work(_file_offline, self.doc_id)
            log.info("brindle: %d edit(s) to %s typed offline go to the plan (%d not yet)", kept, self.doc_id, left)
            await self._reload_windows()
            await self.close()
        elif error == "author_offline":
            self.author_offline, self.blocked = {k: v for k, v in said.items() if k in ("by", "at", "until")}, True
            await self._to_windows(self.state_frame())
        elif error == "frozen":
            self.frozen, self.blocked = said.get("rev") or True, True
            await self._note_frozen()
            await self.note_version()
            await self._to_windows(self.state_frame())
        elif error == "batch_refused":
            # Changes the relay can't take as they are (not under this account's
            # numbers, or built on what it doesn't hold): re-type them on its draft.
            log.warning("brindle: the relay refused a batch of %s (%s): re-typing it", self.doc_id, said.get("reason"))
            self.rebase = True
            await self.close()
        # "conflict" and the rest: the batch goes again with the next flush.

    async def awareness(self, lease: Lease, section: str, data: str) -> None:
        """An app window's caret, passed to the room (never stored). The
        local socket passes it to this machine's other windows itself."""
        if self.conn is not None and len(data) + len(section) < MAX_AWARENESS:
            try:
                await self._send({"type": "awareness", "state": {"section": section, "awareness": data}})
            except (RelayError, OSError):
                log.debug("brindle: a caret didn't reach the relay", exc_info=True)

    async def close(self) -> None:
        """Leave the room cleanly: never read as the author dropping mid-edit."""
        conn, self.conn = self.conn, None
        self.inflight = {}
        if conn is not None:
            try:
                await conn.close(CLOSE_CLEAN)
            except (OSError, RelayError):
                log.debug("brindle: the relay connection didn't close cleanly", exc_info=True)

    async def serve(self) -> None:
        """Read the relay's frames until the connection ends; ping meanwhile."""
        while self.conn is not None:
            if not self.wanted():
                await self.close()
                return
            conn = self.conn
            try:
                text = await asyncio.wait_for(conn.recv(), PING_EVERY)
            except TimeoutError:
                await self._send({"type": "ping"})
                text = ""
            if text is None:
                if self.conn is conn:
                    self.conn, self.inflight = None, {}
                return
            if text:
                await self.handle(text)
            if self.blocked and self.manager.clock() - self._reconciled >= PING_EVERY:
                self._reconciled = self.manager.clock()
                await self.reconcile()

    async def drive(self) -> None:
        """Keep the link up while it is wanted (the manager's task for it)."""
        if not await self.manager.prepare(self.doc_id):
            return
        attempt = 0
        while self.wanted() and not self.manager.stopping:
            try:
                if self.conn is None:
                    await self.connect()
                attempt = 0
                await self.serve()
            except (RelayError, OSError, ValueError) as e:
                log.info("brindle: the live relay link for %s broke: %s", self.doc_id, e)
            except Exception:  # noqa: BLE001 - a link must not take the daemon down
                log.warning("brindle: the live relay link for %s failed", self.doc_id, exc_info=True)
            with _reconnect_work():
                self._unsent = await self.manager.work(unsent, self.doc_id)
            if self.wanted() and not self.manager.stopping and not self.rebase:
                await self.manager.wait(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                attempt += 1


def _parse(text: str) -> dict:
    said = json.loads(text)
    if not isinstance(said, dict):
        raise ValueError("a relay frame is an object")
    return said


async def _elapse(seconds: float) -> None:
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    handle = loop.call_later(seconds, done.set_result, None)
    try:
        await done
    finally:
        handle.cancel()


class Manager:
    """Every doc's relay link on this machine. Runs on the daemon's event loop;
    the database is used from one thread of its own."""

    def __init__(self, transport: Transport | None = None, *, db_factory: Callable[[], DB] = DB,
                 wait: Callable[[float], Awaitable[None]] = _elapse,
                 available: Callable[[], bool] | None = None, drive: bool = True,
                 clock: Callable[[], float] = time.time,
                 review: Callable[[str], dict | None] | None = None) -> None:
        self.transport = transport or RelayTransport()
        self.wait = wait
        self.review = review or _library_review     # the Library's review of a doc, read for a frozen version
        self.clock = clock          # the relay's lock times are its wall clock's
        self.stopping = False
        self._db_factory = db_factory
        self._db: DB | None = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brindle-live-docs")
        self._available = available or _signed_in_to_a_team
        self._drive = drive
        self.links: dict[str, DocLink] = {}
        self._probes: dict[str, asyncio.Task[bool]] = {}
        self._unsupported: set[str] = set()
        self._sweeper: asyncio.Task | None = None

    async def work(self, fn: Callable[..., Any], *args: Any) -> Any:
        """``fn(db, *args)`` on the manager's database thread."""
        def call() -> Any:
            if self._db is None:
                self._db = self._db_factory()
            return fn(self._db, *args)

        loop = asyncio.get_running_loop()
        context = copy_context()
        if _reconnecting.get():
            return await loop.run_in_executor(self._pool, context.run, sweep_timing.run, _RECONNECT_TIMING, call)
        return await loop.run_in_executor(self._pool, context.run, call)

    def link(self, doc_id: str) -> DocLink:
        if doc_id not in self.links:
            self.links[doc_id] = DocLink(self, doc_id)
        return self.links[doc_id]

    def _ensure(self, link: DocLink) -> None:
        if (self._drive and not self.stopping and link.doc_id not in self._unsupported
                and (link.task is None or link.task.done())):
            link.task = asyncio.get_running_loop().create_task(link.drive())

    async def available(self) -> bool:
        return await self.work(lambda _db: self._available())

    async def prepare(self, doc_id: str) -> bool:
        """Confirm the relay before a window advertises live text or state.

        A missing or refusing relay leaves the reader on its HTTP controls.
        Share one initial probe across windows and remember its failure until
        the daemon restarts, so opening readers and sweeping cannot hammer an
        undeployed relay. Once confirmed, ordinary drops keep the live outbox.
        """
        if self.stopping or not await self.available():
            return False

        async def probe() -> bool:
            link = self.link(doc_id)
            try:
                if link.conn is None:
                    await asyncio.wait_for(link.connect(), DRAIN_FOR)
                return True
            except StaleSnapshot:       # the relay answered: the draft moved on meanwhile, so drive() joins again
                return True
            except Exception:  # noqa: BLE001 - live capability is optional; HTTP remains available
                self._unsupported.add(doc_id)
                await link.close()
                log.debug("brindle: live unavailable for %s; using HTTP", doc_id, exc_info=True)
                return False

        if doc_id not in self._probes:
            self._probes[doc_id] = asyncio.create_task(probe())
        return await asyncio.shield(self._probes[doc_id])

    async def open_window(self, doc_id: str, sink: Sink) -> Lease | None:
        """An app window opened ``doc_id``: its lease, with the number it
        writes under once one is free, or None when the relay isn't in use
        here (signed out, no Team plan, air-gapped): the window then writes
        under its own number, re-typed at the first join."""
        if self.stopping or not await self.available():
            return None
        link = self.link(doc_id)
        lease = Lease(doc_id, sink)
        link.windows.append(lease)
        if link.conn is not None:
            await link._lend_numbers(quiet=lease)
            if lease.peer is None and not link.reader:     # none free: join again to register more
                await link.close()
        self._ensure(link)
        return lease

    async def close_window(self, lease: Lease) -> None:
        link = self.links.get(lease.doc_id)
        if link is None or lease not in link.windows:
            return
        link.windows.remove(lease)
        await link.flush()
        if not link.wanted():
            await link.close()

    async def changed(self, doc_id: str) -> None:
        """The replica of ``doc_id`` changed here: send it on."""
        link = self.link(doc_id)
        link._unsent = True
        await link.flush()
        self._ensure(link)

    async def awareness(self, lease: Lease, section: str, data: str) -> None:
        link = self.links.get(lease.doc_id)
        if link is not None:
            await link.awareness(lease, section, data)

    async def freeze(self, doc_id: str, reopen: bool = False) -> str | None:
        """An app window's Freeze (or Reopen): the Library makes the draft's
        text a version out for sign-off (or withdraws it), for the author only.
        The relay tells nobody of either, so this machine's windows are told
        here. Returns why it was refused (for the window that asked), else
        None; a refusal leaves the state, and every unsent edit, as they were.

        A freeze is of what was typed here before it: those edits reach the
        relay (acknowledged) first, else the Library is never asked. While it
        is asked, edits are held (``freezing``: nothing but this clears it, so
        a reconnect or a lock check can't let one race the freeze), and they go
        once it is refused or the version is reopened. One Freeze or Reopen
        runs at a time per doc."""
        from brindle.redact import mask

        link = self.link(doc_id)
        async with link.freeze_lock:
            refused = None
            try:
                if not reopen and not link.frozen:
                    await self._drain(link)
                link.freezing = True
                previous = link.frozen
                link.frozen = await asyncio.to_thread(_library_freeze, doc_id, reopen)
                if previous != link.frozen:
                    from brindle.pro.shared_docs import record_freeze

                    await self.work(record_freeze, doc_id, previous if reopen else link.frozen, reopen, self.clock())
            except Exception as e:  # noqa: BLE001 - refused or unreachable: the windows keep the state they had
                refused = mask(str(e)) or "the Library couldn't be reached"
                log.warning("brindle: couldn't %s %s: %s", "reopen" if reopen else "freeze", doc_id, refused)
            finally:
                link.freezing = False
            link.blocked = bool(link.frozen or link.author_offline)
            await link.note_version()
            await link._to_windows(link.state_frame())
            await link.flush()
            return refused

    async def _drain(self, link: DocLink) -> None:
        """Until every edit this machine holds of the doc is acknowledged by
        the relay; raises RelayError if that can't happen now (no connection,
        a lock holding the outbox back, or not within DRAIN_FOR)."""
        waited = 0.0
        while True:
            await link.flush()
            if not link.inflight and not link._unsent:
                return
            if link.conn is None or link.blocked or waited >= DRAIN_FOR:
                raise RelayError("edits made here haven't reached the relay yet: nothing was frozen")
            await self.wait(DRAIN_STEP)
            waited += DRAIN_STEP

    async def sweep(self) -> None:
        """File edits typed offline that aren't on their plan yet, and start a
        link for every doc whose replica holds unsent edits. Windows still on a
        replica that a Library sync has since replaced (:func:`refresh_draft`,
        in whichever process synced) load the new one."""
        for link in tuple(self.links.values()):
            if link.windows:
                now = await self.work(_made, link.doc_id)
                await link._reload_windows([w for w in link.windows if w.made not in (None, now)])
        for doc_id in await self.work(docs_with_offline):
            await self.work(_file_offline, doc_id)
        if not await self.available():
            return
        for doc_id in await self.work(docs_with_unsent):
            link = self.link(doc_id)
            link._unsent = True
            self._ensure(link)

    async def _sweep_forever(self) -> None:
        while not self.stopping:
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 - the sweep must never stop
                log.debug("brindle: couldn't look for unsent live edits", exc_info=True)
            await self.wait(SWEEP_EVERY)

    def start(self) -> None:
        self._sweeper = asyncio.get_running_loop().create_task(self._sweep_forever())

    async def stop(self) -> None:
        """Close every link cleanly; unsent edits stay in the outbox for the next daemon."""
        self.stopping = True
        if self._sweeper is not None:
            self._sweeper.cancel()
        for link in tuple(self.links.values()):
            await link.close()
            if link.task is not None:
                link.task.cancel()
        for probe in self._probes.values():
            if not probe.done():
                probe.cancel()
        await asyncio.gather(*self._probes.values(), return_exceptions=True)

        def close_db() -> None:
            if self._db is not None:
                self._db.conn.close()
                self._db = None

        await asyncio.get_running_loop().run_in_executor(self._pool, close_db)
        self._pool.shutdown(wait=False)


def _library_freeze(doc_id: str, reopen: bool, *, expected_frozen: int | None = None) -> Any:
    """Freeze the draft as it stands at the Library (its ``rev`` on screen
    being the draft's), or reopen the version out for sign-off. Returns the
    frozen revision, or None once it is open. Raises with the Library's refusal."""
    from brindle.pro import analysis_docs as ad

    def ask(method: str, tail: str, body: dict | None = None) -> dict:
        status, got = ad._call(method, ad._doc_path(doc_id, "/design" + tail), body)
        if status != 200:
            raise RelayError(f"the Library refused it: {got.get('error') or f'HTTP {status}'}", got.get("error"))
        return got

    draft = ask("GET", "/draft")
    if expected_frozen is not None and draft.get("frozen") != expected_frozen:
        raise RelayError("the Library's frozen version has changed", "stale")
    if reopen and draft.get("frozen"):
        ask("POST", "/reopen", {"rev": draft["frozen"]})
    elif not reopen and not draft.get("frozen"):
        ask("POST", "/freeze", {"rev": draft["rev"]})
    return ask("GET", "/draft").get("frozen")


@sweep_timing.timed("live_docs_availability")
def _signed_in_to_a_team() -> bool:
    from brindle.pro import shared_docs

    try:
        shared_docs._require_team(None)
    except Exception:  # noqa: BLE001 - signed out, no Team plan, air-gapped: no relay
        return False
    return True


# -- the real transport: a WebSocket to the Library (wsproto over asyncio streams) ----------------


def _bearer() -> tuple[str, str]:
    """The Library's base URL and a current access token (refreshed if it is
    about to lapse). Raises ``RuntimeError`` when signed out or not entitled."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth

    client, store = ad._session()
    ad.require_entitlement(store)
    warm = auth.warm_access(client, store)     # the daemon's, from memory: no keychain, no refresh lock
    if warm is not None:
        return client.base, warm
    cur = store.load() or {}
    if not cur.get("refresh_token"):
        raise RelayError("not logged in to brindle Pro", "not_logged_in")
    if float(cur.get("access_expires_at") or 0) <= time.time() + auth.ACCESS_SLACK:
        auth.refresh(client, store, cur)
        cur = store.load() or {}
    return client.base, cur.get("access_token") or ""


class RelayTransport:
    """Connects to ``{base}/analysis-docs/{doc}/design/live`` as the signed-in account."""

    def __init__(self, bearer: Callable[[], tuple[str, str]] = _bearer) -> None:
        self._bearer = bearer

    async def connect(self, doc_id: str) -> Connection:
        from urllib.parse import urlsplit

        from brindle import airgap
        from brindle.pro import analysis_docs as ad
        from brindle.pro import auth

        base, token = await asyncio.to_thread(sweep_timing.run, _RECONNECT_TIMING, self._bearer)
        url = base + ad._doc_path(doc_id, "/design/live")
        auth.check_url(url)
        airgap.guard(url, "the live relay")
        parts = urlsplit(url)
        secure = parts.scheme == "https"
        context = None
        if secure:
            context = sweep_timing.run(_RECONNECT_TIMING, ssl.create_default_context)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        port = parts.port or (443 if secure else 80)
        reader, writer = await asyncio.open_connection(parts.hostname, port, ssl=context)
        return await WsConnection.open(reader, writer, parts.netloc, parts.path, token)


class WsConnection:
    """A client WebSocket on an asyncio stream: text frames only."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ws: Any) -> None:
        self._reader, self._writer, self._ws = reader, writer, ws
        self._parts: list[str] = []
        self.closed_code: int | None = None
        self.pongs = 0      # answers to ``ping`` heard so far, counted by ``recv`` as it reads

    @classmethod
    async def open(cls, reader, writer, host: str, target: str, token: str, *,
                   subprotocols: list[str] | None = None,
                   extra_headers: tuple[tuple[bytes, bytes], ...] = ()) -> WsConnection:
        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, RejectConnection, RejectData, Request

        ws = WSConnection(ConnectionType.CLIENT)
        headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
        headers.extend(extra_headers)
        writer.write(ws.send(Request(host=host, target=target, extra_headers=headers,
                                     subprotocols=subprotocols or [])))
        await writer.drain()
        self = cls(reader, writer, ws)
        while True:
            for event in ws.events():
                if isinstance(event, AcceptConnection):
                    return self
                if isinstance(event, (RejectConnection, RejectData)):
                    writer.close()
                    raise RelayError(f"the relay refused the connection (HTTP {getattr(event, 'status_code', '?')})",
                                     "rejected")
            data = await reader.read(65536)
            if not data:
                writer.close()
                raise RelayError("the relay closed the connection during the handshake", "closed")
            ws.receive_data(data)

    async def send(self, text: str) -> None:
        from wsproto.events import TextMessage

        self._writer.write(self._ws.send(TextMessage(data=text)))
        await self._writer.drain()

    async def ping(self) -> None:
        """Ask the peer to prove it is there. Its answer is no frame of ``recv``'s: ``pongs`` goes up."""
        from wsproto.events import Ping

        self._writer.write(self._ws.send(Ping()))
        await self._writer.drain()

    async def recv(self) -> str | None:
        from wsproto.events import CloseConnection, Ping, Pong, TextMessage

        while True:
            for event in self._ws.events():
                if isinstance(event, TextMessage):
                    self._parts.append(event.data)
                    if event.message_finished:
                        text, self._parts = "".join(self._parts), []
                        return text
                elif isinstance(event, Ping):
                    self._writer.write(self._ws.send(event.response()))
                elif isinstance(event, Pong):
                    self.pongs += 1
                elif isinstance(event, CloseConnection):
                    self.closed_code = event.code
                    try:
                        self._writer.write(self._ws.send(event.response()))
                        await self._writer.drain()
                    except Exception:  # noqa: BLE001 - it is going anyway
                        pass
                    self._writer.close()
                    return None
            if self.closed_code is not None:
                return None
            try:
                data = await self._reader.read(65536)
            except (OSError, ssl.SSLError):
                data = b""
            if not data:
                self.closed_code = 1006
                self._writer.close()
                return None
            self._ws.receive_data(data)

    async def close(self, code: int) -> None:
        from wsproto.connection import ConnectionState
        from wsproto.events import CloseConnection

        try:
            if self.closed_code is None and self._ws.state == ConnectionState.OPEN:
                self.closed_code = code
                self._writer.write(self._ws.send(CloseConnection(code=code)))
                await self._writer.drain()
        finally:      # a close frame that fails or is cut short still lets the socket go
            self._writer.close()

