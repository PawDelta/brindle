"""The daemon's guard: a token on every request, and no foreign Origin.

The token is 32 random bytes made at each start and written only to
``~/.brindle/daemon.json`` (0600), so only the user who can read that file can
act, whichever transport they reach the daemon on. An HTTP request sends it as
``Authorization: Bearer <token>``. A WebSocket sends it as its first text
frame after the handshake, never in the URL (URLs end up in logs and
history); the guard accepts the connection itself, checks that frame, and
only then hands the socket to the route, which sees an ordinary new
connection.

A browser always names the page it runs on in ``Origin``: only the app's own
webview (``tauri://localhost``, ``http://tauri.localhost`` on Windows) and
the daemon's own TCP address may. Clients that aren't browsers send none.

Agents run as the same user, so they could read the token too: on the Unix
socket the guard also refuses a caller that is one of a brindle agent's
processes (see :mod:`brindle.daemon.peer`). The exceptions are the routes an
agent's own process must reach (``_hold_route``). They take no token and no
agent check, only the Unix socket with no browser Origin, and each checks its
caller itself:

- the permission hold routes (:mod:`brindle.daemon.holds`): a hook waiting on
  the person's answer is an agent's child. Checked by the hold's own nonce,
  and a hold is registered only for an agent the calling process runs under.
- git's credential helper (:mod:`brindle.github_connect`), which git in an
  agent's pane uses like any other, and the pull request and CI reads made
  with that sign-in, which autopilot's checks under an agent make (changing a
  pull request is a person's route).
- ``POST /v1/launch-env`` (:mod:`brindle.daemon.launch_env`): an agent's pane
  asking, as it starts, for the proxy and certificate settings the daemon
  would have given it (on Windows only to a caller the TCP table names). Answered only to a process of the pane brindle recorded
  for the agent it names (the peer pid's ancestry, ``peer.caller_agents``, as
  for a hold), and only with that agent's own allowlisted settings. Nothing
  else is readable through it, and it changes nothing.

Windows has no Unix socket (``peer.TCP_ONLY``): those routes take the token
there, over TCP, and :func:`brindle.daemon.peer.with_peer` names the calling
process from the kernel's TCP table, once per connection, as each of its
requests' peer pid. With one, the agent check runs as on the Unix socket (a caller it
can't read keeps the token rule on a person's route:
``peer.person_route_refusal``), and the routes that must know the calling
agent (registering a hold, a supervisor's answer, jobs, launch settings, job
kill) check it as there, the token still required. Without one, those refuse.

The telemetry settings route checks its own turn-ons so an authenticated
caller can always turn counts off.

On Windows ``POST /v1/engine/stop`` skips the agent check (the token still
applies): an agent of the same user can end the daemon anyway, and refusing
``brindle daemon stop``'s ask would only make it a hard kill.

The job kill route accepts only a verified agent: on the Unix socket, or
named over TCP on Windows with the token. The job claim
transaction checks that this agent owns or supervises the job.

``POST /v1/plans/{id}/link`` is a person's route that also lets in one verified
agent (``brindle plans link``), named as for job kill and, over TCP, with the
token; the route lets it link only as a supervisor, into its own session."""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from brindle import pidctl
from brindle.daemon import peer

APP_ORIGINS = ("tauri://localhost", "http://tauri.localhost")
FIRST_FRAME_TIMEOUT = 10.0      # seconds a WebSocket has to send its token
WS_UNAUTHORIZED = 4401          # close code for a WebSocket whose first frame isn't the token
WS_FIRST_FRAME_TIMEOUT = 4408   # close code when the first frame misses its deadline
CALLER_TTL = 5.0                # seconds a caller's agent check is reused
CALLER_CHECK_LIMIT = 20.0        # includes time queued behind other caller checks
# Process-wide, so guards cannot grow a separate pool for every connection.
# A stuck process probe must not occupy the daemon's default executor.
_CALLER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="brindle-caller")
CALLER_UNCHECKED = "the caller can't be checked"
TELEMETRY_CALLER_CHECK = "brindle.telemetry_caller_check"
ENGINE_STOP = "/v1/engine/stop"


def _hold_route(path: str) -> bool:
    """A route an agent's own child may call, on the Unix socket alone: the permission
    holds, git's credential helper asking for brindle's GitHub sign-in
    (brindle.github_connect), which git in an agent's pane uses like any other,
    an agent's pane asking for its own launch settings (brindle.daemon.launch_env),
    and the daemon-owned job reservation/receipt/status routes (brindle.daemon.routes_jobs)."""
    from brindle.daemon.holds import PREFIX
    from brindle.daemon.routes_jobs import PREFIX as JOBS_PREFIX
    from brindle.github_connect import CREDENTIAL_PATH, REQUEST_PATH
    from brindle.login_shell_env import FETCH_PATH

    return (
        path == PREFIX
        or path.startswith(PREFIX + "/")
        or path == JOBS_PREFIX
        or (path.startswith(JOBS_PREFIX + "/") and not path.endswith("/kill"))
        or path in (CREDENTIAL_PATH, REQUEST_PATH, FETCH_PATH)
    )


PLAN_LINK_CALLER = "brindle.plan_link_caller"


def _plan_link(scope: Scope) -> bool:
    """``brindle plans link``: ``POST /v1/plans/{id}/link``."""
    parts = scope["path"].split("/")
    return (scope["type"] == "http" and scope.get("method") == "POST" and len(parts) == 5
            and parts[1:3] == ["v1", "plans"] and bool(parts[3]) and parts[4] == "link")


def _windows_stop(scope: Scope) -> bool:
    """A stop request over TCP on Windows: the one way ``brindle daemon stop`` stops it gracefully there."""
    return (pidctl.WINDOWS and peer.PEER_TCP in scope and scope["type"] == "http"
            and scope.get("method") == "POST" and scope["path"] == ENGINE_STOP)


def new_token() -> str:
    return secrets.token_urlsafe(32)


JOB_KILL_CALLER = "brindle.job_kill_caller"


def _job_kill(scope: Scope) -> bool:
    parts = scope["path"].split("/")
    return (scope["type"] == "http" and scope.get("method") == "POST"
            and len(parts) == 5 and parts[1:3] == ["v1", "jobs"]
            and bool(parts[3]) and parts[4] == "kill")


class Guard:
    """ASGI middleware in front of every route."""

    def __init__(self, app: ASGIApp, token: str, port: int | None = None) -> None:
        self.app = app
        self._token = token.encode()
        self._origins = set(APP_ORIGINS)
        # pid, or (pid, birth) for one named over TCP -> (when, agent_caller)
        self._callers: dict[int | tuple[int, int], tuple[float, str | None]] = {}
        self._caller_checks: dict[int | tuple[int, int], asyncio.Future[str | None]] = {}
        self._caller_deadlines: dict[int | tuple[int, int], float] = {}
        if port:
            self._origins |= {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    @property
    def state(self):
        """The wrapped app's state (heavy_read_lane, poller), as if unwrapped."""
        return self.app.state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        origin_ok = "origin" not in headers or headers["origin"] in self._origins
        if scope["type"] == "http" and _hold_route(scope["path"]):
            # A permission hook (an agent's own child) waiting on the person's
            # answer: over the Unix socket only, with no browser Origin, and
            # checked by its own nonce instead (brindle.daemon.holds). So for the
            # others of _hold_route, each of which checks its caller itself.
            # Where there is no Unix socket they come over TCP, with the token
            # instead; a route that needs the caller's pid then refuses.
            # A pid Windows named over TCP (peer.with_peer) still needs the token.
            if "origin" in headers or not (peer.PEER_PID in scope or peer.TCP_ONLY):
                await _reject(send, 403, "forbidden", "this route is for brindle's own hooks and git helper, "
                                                      "on the Unix socket")
            elif (peer.PEER_PID not in scope or peer.PEER_TCP in scope) and not self._bearer_ok(headers):
                await _unauthorized(send)
            else:
                await self.app(scope, receive, send)
            return
        if _job_kill(scope):
            pid = scope.get(peer.PEER_PID)
            if type(pid) is not int or pid <= 0 or "origin" in headers:
                await _reject(send, 403, "forbidden", "job kill requires a verified Unix-socket agent")
                return
            if peer.PEER_TCP in scope and not self._bearer_ok(headers):     # a pid Windows named over TCP
                await _unauthorized(send)
                return
            callers = await asyncio.to_thread(peer.caller_agents, pid)
            if len(callers) != 1:
                await _reject(send, 403, "forbidden", "ambiguous or unverified agent caller")
                return
            scope[JOB_KILL_CALLER] = next(iter(callers))
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("method") == "POST" and scope["path"] == "/v1/active-ping":
            # This route checks turn-ons after reading the body. Any authenticated caller can opt out.
            scope[TELEMETRY_CALLER_CHECK] = partial(self._agent_caller, birth=scope.get(peer.PEER_BIRTH))
            refused = None
        elif _windows_stop(scope):
            # brindle daemon stop asks this way on Windows (lifecycle.ASKS_TO_STOP). An agent of the same
            # user can end the daemon anyway, so refusing the ask would only turn a graceful stop into a
            # hard kill. The token is still required below. On Unix stop is a signal: no exemption there.
            refused = None
        elif peer.PEER_PID in scope:
            refused = peer.person_route_refusal(
                await self._agent_caller(scope[peer.PEER_PID], birth=scope.get(peer.PEER_BIRTH)),
                named_over_tcp=peer.PEER_TCP in scope)
        else:
            refused = None
        if refused and refused != CALLER_UNCHECKED and "origin" not in headers and _plan_link(scope):
            callers = await asyncio.to_thread(peer.caller_agents, scope[peer.PEER_PID])
            if len(callers) == 1:       # one verified agent: the route says what it may link
                if peer.PEER_TCP in scope and not self._bearer_ok(headers):
                    await _unauthorized(send)
                    return
                scope[PLAN_LINK_CALLER] = next(iter(callers))
                await self.app(scope, receive, send)
                return
        if scope["type"] == "websocket":
            if origin_ok and refused == CALLER_UNCHECKED:
                if (await receive())["type"] == "websocket.connect":
                    await send({"type": "websocket.accept"})
                    await send({"type": "websocket.close", "code": 1013})
                return
            if not origin_ok or refused:
                await send({"type": "websocket.close", "code": 1008})   # refused before the handshake: a 403
                return
            await self._websocket(scope, receive, send)
            return
        if not origin_ok:
            await _reject(send, 403, "forbidden", "requests from another origin are refused")
            return
        if refused == CALLER_UNCHECKED:
            await _reject(send, 503, "caller_unavailable", "caller verification is temporarily unavailable")
            return
        if refused:
            await _reject(send, 403, "agent_caller",
                          f"refused: {refused}; the daemon serves the app and people, not agents")
            return
        if not self._bearer_ok(headers):
            await _unauthorized(send)
            return
        await self.app(scope, receive, send)

    async def _agent_caller(self, pid: int, birth: int | None = None) -> str | None:
        """Share a bounded caller check and remember its result for CALLER_TTL.

        Threads cannot be stopped when their waiter expires. Keep the future
        until the worker finishes, including after the deadline or cancellation,
        so repeated requests cannot queue more work for that pid.

        ``birth``: when a caller named over TCP began (Windows, which gives a
        pid to a new process soon after its last one exits): the result is
        kept for that process alone, never for another that gets its pid.
        """
        key: int | tuple[int, int] = pid if birth is None else (pid, birth)
        now = time.monotonic()
        hit = self._callers.get(key)
        if hit is not None and now - hit[0] <= CALLER_TTL:
            return hit[1]
        self._callers = {p: h for p, h in self._callers.items() if now - h[0] <= CALLER_TTL}
        check = self._caller_checks.get(key)
        if check is None:
            try:
                check = asyncio.get_running_loop().run_in_executor(_CALLER_EXECUTOR, peer.agent_caller, pid)
            except Exception:
                return CALLER_UNCHECKED
            self._caller_checks[key] = check
            self._caller_deadlines[key] = now + CALLER_CHECK_LIMIT
            check.add_done_callback(partial(self._caller_checked, key))
        deadline = self._caller_deadlines[key]
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            # One disconnected request must not cancel everyone else's check.
            refused = await asyncio.wait_for(asyncio.shield(check), remaining)
            # Completion and the deadline can become ready in the same turn.
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            return refused
        except Exception:
            # Never expose process data from an exception to the requester.
            return CALLER_UNCHECKED

    def _caller_checked(self, pid: int | tuple[int, int], check: asyncio.Future[str | None]) -> None:
        """Publish the result before removing the in-flight entry.

        This also consumes failures when every request has disconnected.
        Late results are consumed but cannot authorize a caller. Transient
        failures are never cached: the next request starts a new check once
        the previous worker has finished.
        """
        refused = CALLER_UNCHECKED
        if not check.cancelled():
            try:
                result = check.result()
                if time.monotonic() < self._caller_deadlines[pid]:
                    refused = result
            except Exception:
                pass
        if refused != CALLER_UNCHECKED:
            self._callers[pid] = (time.monotonic(), refused)
        self._caller_checks.pop(pid, None)
        self._caller_deadlines.pop(pid, None)

    def _bearer_ok(self, headers: dict[str, str]) -> bool:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and self._token_ok(token)

    def _token_ok(self, token: object) -> bool:
        return isinstance(token, str) and hmac.compare_digest(token.strip().encode(), self._token)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (await receive())["type"] != "websocket.connect":
            return
        await send({"type": "websocket.accept"})
        try:
            first = await asyncio.wait_for(receive(), FIRST_FRAME_TIMEOUT)
        except asyncio.TimeoutError:
            await send({"type": "websocket.close", "code": WS_FIRST_FRAME_TIMEOUT})
            return
        if first["type"] == "websocket.disconnect":
            return
        if first["type"] != "websocket.receive" or not self._token_ok(first.get("text")):
            await send({"type": "websocket.close", "code": WS_UNAUTHORIZED})
            return

        connected = False

        async def route_receive() -> Message:
            nonlocal connected
            if not connected:
                connected = True
                return {"type": "websocket.connect"}
            return await receive()

        async def route_send(message: Message) -> None:
            if message["type"] != "websocket.accept":   # already accepted above
                await send(message)

        await self.app(scope, route_receive, route_send)


async def _unauthorized(send: Send) -> None:
    await _reject(send, 401, "unauthorized", "missing or wrong token (see ~/.brindle/daemon.json)")


async def _reject(send: Send,status: int, code: str, message: str) -> None:
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
