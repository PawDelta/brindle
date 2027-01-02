"""Permission holds: the one channel a person's answer from the app reaches a
waiting permission hook by.

A hook that holds a request (brindle.agents._hold_for_app) makes a random
nonce it keeps only in memory and registers the hold here (``POST
/v1/holds``), before it records the request anywhere: the agent (one the
calling process runs under, by its ancestry), the request's id, and the
digest of the exact request and suggested rule (permissions.request_digest), and when it stops
holding (``hold_until``). It then waits (``POST /v1/holds/{id}/wait``) for
the decision, which only the holder of that nonce is given, and ends the
hold when it stops waiting. The daemon owns the hold's lifetime all the
same: past ``hold_until``, or once its holder stops waiting for
LEASE_SECONDS (a hook killed before it could end it), the hold is gone.

Answers come in only through the person-only inbox route
(service.inbox.answer_permission), which the guard refuses to agent callers:
``claim`` binds the answer to the agent, the request and its digest (an
answer to a request that differs from the one the hook recorded is
refused), ``release`` hands it to the hook. The one other is a worker's
supervisor's, while the hold is still with it (``supervise_until``): the
supervise route, which tells the supervisor by the calling process's
ancestry (brindle.permission_routing.answer). Nothing in the database is ever
taken as an answer. Where the daemon has a Unix socket the hook finds it by
its fixed path, not by anything in daemon.json. On Windows (peer.TCP_ONLY)
it must read the port and token from daemon.json, which any process of this
user can rewrite, so it takes an answer only from a listener that passes
_daemon_behind: one traced to an agent, one the kernel can't name, or one
that isn't the file's pid is refused; one detached or re-parented out of
every agent's ancestry is still obeyed, the same limit brindle.daemon.peer
documents for the daemon's own check of who may answer.

The hold routes are the only ones a process descended from an agent may
call (a hook is one), over the Unix socket without the token, or on Windows
over loopback TCP with it: the nonce is what they check (see
brindle.daemon.auth)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import secrets
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle import sweep_timing

log = logging.getLogger(__name__)
PREFIX = "/v1/holds"
WAIT_SECONDS = 20.0      # longest one wait call lasts before the hook asks again
WAIT_STEP = 0.1          # seconds between a wait's looks at its hold (no thread is held meanwhile)
MAX_PER_AGENT = 16       # holds at once, per agent and in all
MAX_HOLDS = 256
# Seconds a hold lives past its holder's last wait: a hook that vanished
# without ending it (killed, crashed) stops renewing, and its hold lapses.
LEASE_SECONDS = 60.0
OUTCOMES_KEPT = 1024     # how many ended holds' outcomes are remembered
CALL_SECONDS = 5.0       # longest a hook's register, end or a supervisor's answer waits on the daemon


def _bytes(text: str) -> bytes:
    """Any str a caller can send (JSON decodes lone surrogates too) as bytes."""
    return text.encode("utf-8", "surrogatepass")


def _hash(nonce: str) -> str:
    return hashlib.sha256(_bytes(nonce)).hexdigest()


def _same(a: str, b: str) -> bool:
    """A constant-time comparison of caller-sent text that never raises."""
    return hmac.compare_digest(_bytes(a), _bytes(b))


@dataclass
class Hold:
    agent_id: str
    request_id: str
    digest: str
    nonce_hash: str
    hold_until: float              # when the hold ends whatever happens (the hook's permission_hold_seconds)
    lease_until: float             # when it lapses unless its holder waits again
    answer: str | None = None      # claimed by a person's answer
    released: bool = False         # handed to the hook
    # Until when the worker's supervisor may answer it, before the person sees it
    # (brindle.permission_routing); None: the person's alone (person-only, or escalated).
    supervise_until: float | None = None
    supervised_for: float = 0.0    # how long that was, for the person's note once it ran out
    escalation: str | None = None  # the supervisor's reason for handing it to the person
    # The request with the CLI's complete tool input (permission_routing.join_key): holds
    # that share it are the same request, settled by one supervisor answer. None: joins nothing.
    join_key: str | None = None
    # Registered while the same request of the agent's waited on its supervisor,
    # unanswered: the supervisor's answer to that one settles this one too (``settle``).
    joined: bool = False
    # What the person's answer keeps once the hook took it and said so (``deliver``, ``ack``).
    on_consume: Callable[[], None] | None = None
    # Whether an answer may keep a grant for what is asked (``deliver``'s on_consume): False
    # where a grant couldn't take effect (a native call the shared permission policy asks about).
    keepable: bool = True
    # The receipt given out with the released answer (``receipt``), which ``ack`` needs:
    # one per answer, in memory only, given only to its nonce's holder.
    receipt: str | None = None

    def answerable(self, digest: str | None) -> bool:
        return self.answer is None and digest is not None and _same(self.digest, digest)

    def with_supervisor(self, channel: str, now: float) -> bool:
        """Whether the request, recorded with ``channel``, is still its supervisor's to answer first."""
        return channel == "supervisor" and self.supervised(now)

    def supervised(self, now: float) -> bool:
        return self.supervise_until is not None and now < self.supervise_until

    def routed_note(self, now: float) -> str | None:
        """Why the person sees a request its supervisor had first, if it had."""
        if self.escalation is not None:
            return f"Supervisor escalated: {self.escalation}" if self.escalation else "Supervisor escalated this"
        if self.supervise_until is not None and now >= self.supervise_until:
            span = self.supervised_for
            return f"Supervisor didn't answer in {round(span / 60)} min" if span >= 60 else \
                f"Supervisor didn't answer in {round(span)}s"
        return None


class Holds:
    """The daemon's live holds, in memory only. The daemon owns their
    lifetime: a hold is live until its ``hold_until`` and while its holder
    keeps waiting on it (its lease); past either it is gone, can't be
    claimed or released, and frees its place. ``clock``: wall time, for tests.

    How each hold left is kept (``outcome``): "consumed" (its hook took the
    person's answer), "expired" (past hold_until or its lease), "ended" (its
    hook stopped holding first) or "dropped" (its agent was closed). Only
    "consumed" means an answer reached the hook."""

    def __init__(self, clock=time.time) -> None:
        self._holds: dict[str, Hold] = {}
        self._outcomes: dict[str, str] = {}
        self._changed = threading.Lock()
        self.clock = clock

    def _leave(self, request_id: str, outcome: str) -> Hold:
        """Remove a hold, keeping how it left (with the lock held)."""
        self._outcomes[request_id] = outcome
        while len(self._outcomes) > OUTCOMES_KEPT:
            del self._outcomes[next(iter(self._outcomes))]
        return self._holds.pop(request_id)

    def _purge(self) -> None:
        """Drop the holds past their hold_until or lease (with the lock held)."""
        now = self.clock()
        for request_id in [r for r, h in self._holds.items() if now >= min(h.hold_until, h.lease_until)]:
            self._leave(request_id, "expired")

    def outcome(self, request_id: str) -> str | None:
        """How the hold left (see the class), or None while it is live (or unknown)."""
        with self._changed:
            self._purge()
            return self._outcomes.get(request_id)

    def register(self, agent_id: str, request_id: str, digest: str, nonce: str, hold_until: float,
                 supervise_until: float | None = None, join_key: str | None = None, *,
                 keepable: bool = True) -> bool:
        """False when the id is held already, the hold would already be over,
        or the agent (or everyone) holds too many live ones. ``supervise_until``:
        its supervisor may answer it until then (``settle``); it joins the same
        request (``join_key``) already waiting there unanswered, if one is
        (``joined``). ``keepable``: Hold.keepable."""
        with self._changed:
            self._purge()
            now = self.clock()
            mine = sum(h.agent_id == agent_id for h in self._holds.values())
            if (request_id in self._holds or hold_until <= now or mine >= MAX_PER_AGENT
                    or len(self._holds) >= MAX_HOLDS):
                return False
            if supervise_until is not None:
                supervise_until = min(supervise_until, hold_until)
            self._holds[request_id] = Hold(
                agent_id, request_id, digest, _hash(nonce), hold_until, now + LEASE_SECONDS,
                supervise_until=supervise_until, supervised_for=max(0.0, (supervise_until or now) - now),
                join_key=join_key if supervise_until is not None else None,
                joined=supervise_until is not None and bool(self._waiting_on_supervisor(agent_id, join_key, now)),
                keepable=keepable)
            self._outcomes.pop(request_id, None)
            return True

    def held(self, agent_id: str, request_id: str) -> Hold | None:
        """The agent's live hold ``request_id``, if it is one."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            return hold if hold is not None and hold.agent_id == agent_id else None

    def of_agent(self, agent_id: str) -> list[Hold]:
        """Every live hold of the agent's."""
        with self._changed:
            self._purge()
            return [h for h in self._holds.values() if h.agent_id == agent_id]

    def agents(self) -> list[str]:
        """The agents with a live hold, in the order their holds were registered."""
        with self._changed:
            self._purge()
            return list(dict.fromkeys(h.agent_id for h in self._holds.values()))

    def order(self) -> list[str]:
        """Every live hold's request id, in the order they were registered."""
        with self._changed:
            self._purge()
            return list(self._holds)

    def drop_agent(self, agent_id: str) -> None:
        """The agent was closed: none of its holds can be answered any more."""
        with self._changed:
            for request_id in [r for r, h in self._holds.items() if h.agent_id == agent_id]:
                self._leave(request_id, "dropped")

    def claim(self, agent_id: str, request_id: str, digest: str, answer: str) -> bool:
        """Claim the hold for ``answer``, the person's: False when it isn't
        held (or no longer live), is another agent's, answers a request that
        differs from the one the hook recorded, or another answer won."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if hold is None or hold.agent_id != agent_id or not hold.answerable(digest):
                return False
            hold.answer = answer
            return True

    def _waiting_on_supervisor(self, agent_id: str, join_key: str | None, now: float) -> list[Hold]:
        """The agent's holds of this request (``join_key``; None: none) still
        with its supervisor, unanswered (lock held)."""
        if join_key is None:
            return []
        return [h for h in self._holds.values()
                if h.agent_id == agent_id and h.join_key == join_key and h.supervised(now) and h.answer is None]

    def settle(self, agent_id: str, request_id: str, answer: str | None, reason: str = "") -> list[str]:
        """The supervisor's ``answer`` to the agent's request ``request_id``,
        handed to its hook at once, or (None) the request handed to the person
        with ``reason``; the same for every identical request of the agent's
        still waiting on the supervisor. In one step with ``register``, so a
        duplicate either joins before and is settled here, or comes after and
        is asked about afresh. Empty when ``request_id`` isn't the agent's,
        live, with its supervisor and unanswered."""
        with self._changed:
            self._purge()
            now = self.clock()
            hold = self._holds.get(request_id)
            if hold is None or hold.agent_id != agent_id or hold.answer is not None or not hold.supervised(now):
                return []
            same = self._waiting_on_supervisor(agent_id, hold.join_key, now) or [hold]
            for h in same:
                if answer is None:
                    h.supervise_until, h.escalation = None, reason
                else:
                    h.answer, h.released = answer, True
            return [h.request_id for h in same]

    def release(self, agent_id: str, request_id: str) -> bool:
        """Hand a claimed answer to the hook: False when the hold ended (or
        lapsed) meanwhile."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if hold is None or hold.agent_id != agent_id or hold.answer is None or hold.released:
                return False
            hold.released = True
            return True

    def deliver(self, agent_id: str, request_id: str, digest: str, answer: str,
                on_consume: Callable[[], None] | None = None) -> bool:
        """``claim`` and ``release`` in one step: the person's ``answer``
        handed to the hook at once. False, with nothing changed, when it
        isn't held (or no longer live), is another agent's, answers a request
        that differs from the one held, or another answer won.
        ``on_consume`` (keeping what the answer allows from now on) runs
        only once the hook has taken the answer (``take``) and confirmed it
        got it (``ack``): a hold that expires, ends or is dropped first, or
        whose answer never reaches its holder, runs it never."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if (hold is None or hold.agent_id != agent_id or hold.answer is not None
                    or not _same(hold.digest, digest)):
                return False
            hold.answer, hold.released, hold.on_consume = answer, True, on_consume
            return True

    def unclaim(self, agent_id: str, request_id: str) -> None:
        with self._changed:
            hold = self._holds.get(request_id)
            if hold is not None and hold.agent_id == agent_id and not hold.released:
                hold.answer = None

    def take(self, request_id: str, nonce: str) -> tuple[bool, str | None]:
        """For the hook holding ``nonce``, without blocking: (whether the hold
        is its own and still live, the answer released to it, if any). Its
        waiting renews the lease; an answer taken ends the hold, unless it
        keeps something: that one ends with the holder's ``ack``."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if hold is None or not hmac.compare_digest(hold.nonce_hash, _hash(nonce)):
                return False, None
            if not hold.released or hold.on_consume is not None:
                # One with something to keep stays until its holder confirms it got the
                # answer (``ack``): a reply lost on the way keeps nothing.
                hold.lease_until = self.clock() + LEASE_SECONDS
                return True, hold.answer if hold.released else None
            self._leave(request_id, "consumed")
            return True, hold.answer

    def receipt(self, request_id: str, nonce: str) -> str | None:
        """For the answer ``take`` just gave the holder of ``nonce``, when it
        keeps something: its receipt, sent with that answer (the wait route)
        and needed to ``ack`` it. One per answer: a wait asked again gets the
        same one, so whichever reply reaches the holder, its ack counts.
        None when there is nothing to acknowledge."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if (hold is None or not hmac.compare_digest(hold.nonce_hash, _hash(nonce)) or not hold.released
                    or hold.on_consume is None):
                return None
            if hold.receipt is None:
                hold.receipt = secrets.token_urlsafe(32)
            return hold.receipt

    def ack(self, request_id: str, nonce: str, receipt: str) -> bool:
        """The holder of ``nonce`` got its released answer, as the
        ``receipt`` that came with it shows: the hold is consumed, and what
        the answer keeps (``deliver``'s ``on_consume``) is kept now. False
        when nothing was kept: not its hold, no receipt given out for it (an
        ack before the answer reached the holder) or another one, or the hold
        ended, expired or was dropped first (which discards it), or keeping
        it failed."""
        with self._changed:
            self._purge()
            hold = self._holds.get(request_id)
            if (hold is None or not hmac.compare_digest(hold.nonce_hash, _hash(nonce)) or not hold.released
                    or hold.on_consume is None or hold.receipt is None
                    or not _same(hold.receipt, receipt)):
                return False
            self._leave(request_id, "consumed")
        try:
            hold.on_consume()   # outside the lock: the answer is the holder's whatever happens here
        except Exception:
            log.warning("permission hold %s: keeping its answer failed", request_id, exc_info=True)
            return False
        return True

    async def wait(self, request_id: str, nonce: str, seconds: float) -> tuple[bool, str | None]:
        """``take``, looking again every WAIT_STEP for up to ``seconds``: on
        the event loop, so a waiting hook holds no thread the daemon's other
        routes need."""
        deadline = time.monotonic() + seconds
        while True:
            held, answer = sweep_timing.run("permission_hold", self.take, request_id, nonce)
            if not held or answer is not None or time.monotonic() >= deadline:
                return held, answer
            await asyncio.sleep(WAIT_STEP)

    def end(self, request_id: str, nonce: str) -> None:
        """The hook stopped waiting: no answer reaches it from now on."""
        with self._changed:
            hold = self._holds.get(request_id)
            if hold is not None and hmac.compare_digest(hold.nonce_hash, _hash(nonce)):
                self._leave(request_id, "ended")


HOLDS = Holds()
RESENDS = Holds()
RESEND_PREFIX = "resend-"


def _holds_for(request_id: str) -> Holds:
    # Resend controls share the worker transport but never enter permission routing.
    return RESENDS if request_id.startswith(RESEND_PREFIX) else HOLDS


# -- the hook-facing routes ---------------------------------------------------------------------


def _str(body: object, key: str) -> str | None:
    value = body.get(key) if isinstance(body, dict) else None
    return value if isinstance(value, str) and value else None


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def register(request: Request) -> JSONResponse:
    """A hook's hold, for an agent it runs under (by its processes' ancestry)."""
    from brindle.daemon import events, peer

    body = await _body(request)
    fields =[_str(body, k) for k in ("agent_id", "request_id", "digest", "nonce")]
    hold_until = body.get("hold_until")
    if not all(fields) or not isinstance(hold_until, (int, float)) or isinstance(hold_until, bool):
        return JSONResponse({"error": {"code": "invalid",
                                       "message": "agent_id, request_id, digest, nonce and hold_until"}}, 400)
    supervise_until = body.get("supervise_until")
    if supervise_until is not None and (not isinstance(supervise_until, (int, float)) or isinstance(supervise_until, bool)):
        return JSONResponse({"error": {"code": "invalid", "message": "supervise_until is a number"}}, 400)
    join_key = _str(body, "join_key")
    pid = request.scope.get(peer.PEER_PID)
    if pid is None or fields[0] not in await asyncio.to_thread(peer.caller_agents, pid):
        return JSONResponse({"error": {"code": "forbidden", "message": "a hook holds only its own agent's requests"}}, 403)
    store = _holds_for(fields[1])
    if store is RESENDS:
        if not store.register(*fields, float(hold_until), keepable=False):
            return JSONResponse({"error": {"code": "conflict", "message": "resend wait unavailable"}}, 409)
        return JSONResponse({"held": True})
    # Checked last: the await above is where the app may have just gone. A request
    # the supervisor answers first needs no app until it is the person's (wait).
    if supervise_until is None and not events.connected:
        return JSONResponse({"error": {"code": "no_app", "message": "no app is connected to answer"}}, 503)
    if not HOLDS.register(*fields, float(hold_until),
                          float(supervise_until) if supervise_until is not None else None, join_key,
                          keepable=body.get("keepable") is not False):
        return JSONResponse({"error": {"code": "conflict", "message": "already held, or too many holds"}}, 409)
    hold = HOLDS.held(fields[0], fields[1])
    return JSONResponse({"held": True, "joined": bool(hold and hold.joined)})


async def chat_verb(request: Request) -> JSONResponse:
    """A Team chat verb (brindle.chat_verbs) for the agent it runs under, by its processes' ancestry."""
    from brindle import chat_verbs
    from brindle.daemon import peer
    from brindle.db import DB

    body = await _body(request)
    agent_id = _str(body, "agent_id") or ""
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    pid = request.scope.get(peer.PEER_PID)
    if pid is None or agent_id not in await asyncio.to_thread(peer.caller_agents, pid):
        return JSONResponse({"error": {"code": "forbidden", "message": "a verb runs only for its own agent"}}, 403)

    def run() -> str:
        db = DB()       # on the thread that uses it
        try:
            return chat_verbs.run(db, agent_id, request.path_params["verb"], args)
        finally:
            db.conn.close()
    try:
        return JSONResponse({"text": await asyncio.to_thread(run)})
    except chat_verbs.VerbError as e:
        return JSONResponse({"error": {"code": "refused", "message": str(e)}}, 409)
    except (ValueError, TypeError) as e:
        return JSONResponse({"error": {"code": "invalid", "message": str(e)[:300]}}, 400)


async def wait(request: Request) -> JSONResponse:
    from brindle.daemon import events

    body = await _body(request)
    nonce = _str(body, "nonce") or ""
    seconds = body.get("seconds")
    seconds = min(float(seconds), WAIT_SECONDS) if isinstance(seconds, (int, float)) and seconds > 0 else WAIT_SECONDS
    request_id = request.path_params["id"]
    store = _holds_for(request_id)
    hold = store._holds.get(request_id)
    if (store is HOLDS and hold is not None and not hold.released
            and not hold.supervised(store.clock()) and not events.connected):
        # Past its supervisor and no app to show it in: let go, so the CLI's own prompt asks.
        store.end(request_id, nonce)
        return JSONResponse({"held": False, "answer": None})
    held, answer = await store.wait(request_id, nonce, seconds)
    reply: dict = {"held": held, "answer": answer}
    receipt = store.receipt(request_id, nonce) if answer is not None else None
    if receipt is not None:
        reply["receipt"] = receipt  # only a reply with the answer carries it: an ack without it keeps nothing
    return JSONResponse(reply)


async def end(request: Request) -> JSONResponse:
    request_id = request.path_params["id"]
    _holds_for(request_id).end(request_id, _str(await _body(request), "nonce") or "")
    return JSONResponse({"held": False})


async def ack(request: Request) -> JSONResponse:
    """The holder got the answer ``wait`` gave it, with its receipt: what it keeps is kept (Holds.ack)."""
    body = await _body(request)
    request_id, nonce, receipt = request.path_params["id"], _str(body, "nonce") or "", _str(body, "receipt") or ""
    return JSONResponse({"kept": await asyncio.to_thread(HOLDS.ack, request_id, nonce, receipt)})


async def supervise(request: Request) -> JSONResponse:
    """A supervisor's answer to its worker's request (brindle.permission_routing.answer):
    who is calling is read from the calling process's ancestry, never from the body."""
    from brindle import permission_routing
    from brindle.daemon import peer
    from brindle.db import DB

    body = await _body(request)
    pid = request.scope.get(peer.PEER_PID)
    callers = await asyncio.to_thread(peer.caller_agents, pid) if pid is not None else set()
    reason = body.get("reason")

    def run() -> dict:
        db = DB()       # on the thread that uses it: a connection stays on its own thread
        try:
            return permission_routing.answer(db, callers, _str(body, "agent_id") or "", request.path_params["id"],
                                             _str(body, "answer") or "", reason if isinstance(reason, str) else "")
        finally:
            db.conn.close()
    try:
        out = await asyncio.to_thread(run)
    except permission_routing.RoutingError as e:
        return JSONResponse({"error": {"code": e.code, "message": str(e)}}, e.status)
    return JSONResponse(out)


async def app_presence(request: Request) -> JSONResponse:
    """Whether an app can answer a hold, for MCP and detached task helpers.

    Like the other hold routes this is Unix-socket-only and callable by an
    agent's own process. It exposes no session data and cannot change state.
    The event stream counter belongs to this daemon, never to the caller."""
    from brindle.daemon import events

    return JSONResponse({"connected": bool(events.connected)})


LIVE_PATH = PREFIX + "/live"


def live_request_ids(agent_id: str, request_ids: list[str], *, rows: dict[str, list[str]] | None = None,
                     local_only: bool = False) -> set[str] | None:
    """Find unanswered named holds, or None when the daemon can't confirm the result.

    With ``rows`` (each request's recorded [digest, channel]), only those the
    person can answer now, as the Inbox shows them.
    """
    def matches(hold: Hold) -> bool:
        if rows is None:
            return hold.answer is None
        digest, channel = rows.get(hold.request_id, (None, ""))
        return hold.answerable(digest) and not hold.with_supervisor(channel, HOLDS.clock())

    local = {h.request_id: h for h in HOLDS.of_agent(agent_id)}
    named = set(request_ids)
    live = {rid for rid in named & local.keys() if matches(local[rid])}
    missing = named - local.keys()
    if missing and not local_only:
        remote = live_requests(agent_id, sorted(missing), rows=rows)
        if remote is None:
            return None
        live.update(missing.intersection(remote))
    return live


async def live(request: Request) -> JSONResponse:
    """Which of the request ids a caller names are an agent's live holds no
    answer has reached yet, for callers in other processes:
    its own HOLDS is empty. It answers only about ids the caller already holds
    (from the database), so no caller learns an id it didn't name; a sidebar,
    which runs in an agent's window, may ask, like the hooks."""
    from brindle import autopilot
    from brindle.daemon import peer
    from brindle.db import DB

    body = await _body(request)
    agent_id = _str(body, "agent_id") or ""
    named = body.get("request_ids")
    named = [r for r in named if isinstance(r, str)] if isinstance(named, list) else []
    recorded = body.get("rows")
    rows = None if "rows" not in body else {
        rid: row for rid, row in (recorded.items() if isinstance(recorded, dict) else ())
        if isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) for v in row)}
    pid = request.scope.get(peer.PEER_PID)
    callers = await asyncio.to_thread(peer.caller_agents, pid) if pid is not None else set()

    def same_session() -> bool:
        db = DB()       # on the thread that uses it
        try:
            root = autopilot.root_of(db, agent_id) if agent_id else None
            return root is not None and any(autopilot.root_of(db, c) == root for c in callers)
        finally:
            db.conn.close()
    # Only an agent of the named agent's own session may ask: a named id is a filter, not leave.
    if not callers or not await asyncio.to_thread(same_session):
        return JSONResponse({"error": {"code": "forbidden", "message": "not an agent of that session"}}, 403)
    matches = live_request_ids(agent_id, named, rows=rows, local_only=True)
    return JSONResponse({"requests" if rows is None else "answerable": sorted(matches or ())})


def live_requests(agent_id: str, request_ids: list[str], *, rows: dict[str, list[str]] | None = None) -> list[str] | None:
    """``live`` above, from any process: those of ``request_ids`` that are live;
    None when the daemon can't say."""
    body: dict = {"agent_id": agent_id, "request_ids": request_ids}
    if rows is not None:
        body["rows"] = {rid: rows[rid] for rid in request_ids if rid in rows}
    got = call(LIVE_PATH, body, CALL_SECONDS)
    # An older daemon can confirm liveness without understanding the rows filter.
    requests = got.get("requests" if rows is None else "answerable") if got is not None else None
    return requests if isinstance(requests, list) and all(isinstance(r, str) for r in requests) else None


ROUTES = [
    Route(PREFIX, register, methods=["POST"]),
    Route(PREFIX + "/app", app_presence, methods=["POST"]),
    Route(LIVE_PATH, live, methods=["POST"]),
    Route(PREFIX + "/chat/{verb}", chat_verb, methods=["POST"]),
    Route(PREFIX + "/{id}/wait", wait, methods=["POST"]),
    Route(PREFIX + "/{id}/end", end, methods=["POST"]),
    Route(PREFIX + "/{id}/ack", ack, methods=["POST"]),
    Route(PREFIX + "/{id}/supervise", supervise, methods=["POST"]),
]


# -- the hook's side ----------------------------------------------------------------------------


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


_DAEMONS: set[tuple[int, int]] = set()     # (pid, when it began) of listeners _daemon_behind passed


def _listener(sock: socket.socket):
    """The process the kernel's TCP table names at the far end of ``sock``,
    held open (peer.PinnedPeer), or None when it can't be named for sure."""
    from brindle.daemon import peer

    return peer.pin_tcp_peer(sock.getpeername()[:2], sock.getsockname()[:2])


def _daemon_behind(sock: socket.socket, info: dict) -> bool:
    """Whether to take answers from the process behind ``sock`` as from the
    daemon ``info`` (daemon.json) names. The file proves nothing alone: any
    process of this user can rewrite it, an agent's too, to name a listener
    of its own with that listener's pid and when it began. So the pid the
    kernel gives for the connection's far end must be the file's, and
    peer.agent_caller (the rule the daemon refuses an agent's answer by)
    must find no agent in its ancestry. A listener traced to an agent, one
    that can't be named or checked, or one that isn't the file's pid is
    refused. A listener detached or re-parented out of every agent's
    ancestry is still obeyed: the same limit peer.py documents for that
    rule, and such a process could read the token and answer through the
    real daemon anyway."""
    from brindle.daemon import peer

    pinned = _listener(sock)
    if pinned is None:
        return False
    try:
        if pinned.pid != info.get("pid"):
            return False
        if (pinned.pid, pinned.birth) in _DAEMONS:     # pinned, so no other process with its pid
            return True
        try:
            refused = peer.agent_caller(pinned.pid)
        except Exception:  # noqa: BLE001 - the listener or the agent panes can't be read: not checked
            return False
        if refused is not None:
            return False
        _DAEMONS.add((pinned.pid, pinned.birth))
        return True
    finally:
        pinned.close()


class _TcpConnection(http.client.HTTPConnection):
    """To the daemon daemon.json names, on loopback, each request with its
    token. Only to one that runs: the port of one that died may be anyone's
    by now, and whoever has it would get the request and could answer it.
    And only once the process listening there passes _daemon_behind, before
    anything is sent: a listener traced to an agent, unnameable or not the
    file's pid is refused; one detached out of every agent's ancestry is
    still obeyed (the limit peer.py documents)."""

    def __init__(self, timeout: float) -> None:
        super().__init__("127.0.0.1", timeout=timeout)
        self._info: dict | None = None

    def request(self, method, url, body=None, headers=None, **kwargs) -> None:
        from brindle.daemon import lifecycle

        info = lifecycle.running()
        if info is None or not isinstance(info.get("port"), int) or not isinstance(info.get("token"), str):
            raise ConnectionRefusedError("no brindle daemon listens on TCP")
        self.port, self._info = info["port"], info
        super().request(method, url, body, {**(headers or {}), "Authorization": f"Bearer {info['token']}"}, **kwargs)

    def connect(self) -> None:
        super().connect()
        if self._info is None or not _daemon_behind(self.sock, self._info):
            self.sock.close()
            self.sock = None
            raise ConnectionRefusedError("the process on the daemon's port isn't brindle's daemon")


def daemon_connection(seconds: float) -> http.client.HTTPConnection:
    """A connection to this user's daemon, not opened yet, on the transport
    this platform's clients use: its Unix socket (its fixed path: nothing read
    from daemon.json), or TCP with the token where it has none (Windows).
    Every client in Python connects with this. A request on it raises OSError
    when no daemon is there."""
    from brindle.daemon import lifecycle, peer

    return _TcpConnection(seconds) if peer.TCP_ONLY else _UnixConnection(str(lifecycle.socket_path()), seconds)


def post(path: str, body: dict, timeout: float) -> tuple[int, dict] | None:
    """POST ``body`` to the daemon's hold route ``path`` (daemon_connection):
    its status and JSON body, or None when it can't be reached or answers
    with no JSON object."""
    conn = daemon_connection(timeout)
    try:
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        return (resp.status, data) if isinstance(data, dict) else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def call(path: str, body: dict, timeout: float) -> dict | None:
    """``post``, None also when the daemon answers with an error."""
    got = post(path, body, timeout)
    return got[1] if got is not None and got[0] == 200 else None


def app_connected() -> bool:
    """Ask the daemon that owns the app's event stream, from any process.

    Do not consult events.connected here: MCP servers and detached workers
    each import their own zero-valued counter. An unreachable daemon means
    no app can answer; no cached presence survives a disconnect or restart.
    The daemon's synchronous task handlers also use this cheap async route,
    which needs neither a database connection nor a worker thread."""
    state = call(PREFIX + "/app", {}, CALL_SECONDS)
    return state is not None and state.get("connected") is True


class Holder:
    """A hook's hold on one request: its nonce stays here, in memory."""

    joined = False      # the daemon joined it to the same request waiting on the supervisor (Holds.register)

    def __init__(self, agent_id: str, request_id: str, digest: str) -> None:
        self.agent_id, self.request_id, self.digest = agent_id, request_id, digest
        self.nonce = secrets.token_urlsafe(32)
        self.receipt: str | None = None   # given with an answer that keeps something (Holds.receipt)

    def register(self, hold_until: float, supervise_until: float | None = None, join_key: str | None = None, *,
                 keepable: bool = True) -> bool:
        """Whether the daemon holds it now, until ``hold_until`` at most
        (False: no daemon to answer through), with the worker's supervisor
        until ``supervise_until`` when given (``join_key``, ``keepable``:
        Holds.register's)."""
        body: dict = {"agent_id": self.agent_id, "request_id": self.request_id, "digest": self.digest,
                      "nonce": self.nonce, "hold_until": hold_until}
        if not keepable:
            body["keepable"] = False
        if supervise_until is not None:
            body["supervise_until"] = supervise_until
        if join_key is not None:
            body["join_key"] = join_key
        got = call(PREFIX, body, CALL_SECONDS)
        self.joined = bool(got and got.get("joined"))
        return got is not None

    def wait(self, seconds: float) -> tuple[bool, str | None]:
        """(still held, the person's answer if one came within ``seconds``)."""
        got = call(f"{PREFIX}/{self.request_id}/wait", {"nonce": self.nonce, "seconds": seconds},
                   timeout=seconds + 10)
        if got is None:
            return False, None
        answer, receipt = got.get("answer"), got.get("receipt")
        if isinstance(receipt, str):
            self.receipt = receipt
        return bool(got.get("held")), answer if isinstance(answer, str) else None

    def ack(self) -> bool:
        """Say the answer ``wait`` gave arrived, with the receipt that came
        with it: whether what it keeps was kept."""
        if self.receipt is None:
            return False
        got = call(f"{PREFIX}/{self.request_id}/ack", {"nonce": self.nonce, "receipt": self.receipt}, CALL_SECONDS)
        return bool(got and got.get("kept"))

    def end(self) -> None:
        call(f"{PREFIX}/{self.request_id}/end", {"nonce": self.nonce}, timeout=5.0)


class LocalHolder(Holder):
    """A hold the daemon itself asks for, on a thread of its own (a supervisor's Team chat file): taken
    in this process. The hold routes take one only from a process under the agent's pane (``register``),
    which the daemon never is; that check stays for every caller from outside."""

    def register(self, hold_until: float, supervise_until: float | None = None, join_key: str | None = None, *,
                 keepable: bool = True) -> bool:
        from brindle.daemon import events

        if supervise_until is None and not events.connected:
            return False
        if not HOLDS.register(self.agent_id, self.request_id, self.digest, self.nonce, hold_until,
                              supervise_until, join_key, keepable=keepable):
            return False
        hold = HOLDS.held(self.agent_id, self.request_id)
        self.joined = bool(hold and hold.joined)
        return True

    def wait(self, seconds: float) -> tuple[bool, str | None]:
        from brindle.daemon import events

        hold = HOLDS.held(self.agent_id, self.request_id)
        if (hold is not None and not hold.released and not hold.supervised(HOLDS.clock())
                and not events.connected):
            self.end()      # as the wait route: no app to show it in
            return False, None
        return asyncio.run(HOLDS.wait(self.request_id, self.nonce, seconds))

    def end(self) -> None:
        HOLDS.end(self.request_id, self.nonce)
