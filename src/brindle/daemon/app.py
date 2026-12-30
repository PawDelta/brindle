"""The daemon's routes, all under ``/v1``, behind :class:`brindle.daemon.auth.Guard`."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import time

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import brindle
from brindle import airgap, chat, debuglog, library_timing, spawn, sweep_timing, visuals
from brindle.config import db_path
from brindle.daemon import routes_read
from brindle.daemon.auth import Guard
from brindle.daemon.events import events
from brindle.daemon.holds import ROUTES as HOLD_ROUTES
from brindle.daemon.launch_env import ROUTES as LAUNCH_ENV_ROUTES
from brindle.daemon.pty_view import pty_view
from brindle.daemon.routes_active_ping import ROUTES as ACTIVE_PING_ROUTES
from brindle.daemon.routes_actions import ROUTES as ACTIONS
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.daemon.routes_coding_tools import ROUTES as CODING_TOOL_ROUTES
from brindle.daemon.routes_goal import ROUTES as GOAL_ROUTES
from brindle.daemon.routes_jobs import ROUTES as JOB_ROUTES
from brindle.daemon.routes_local_models import ROUTES as LOCAL_MODEL_ROUTES
from brindle.daemon.routes_org_permissions import ROUTES as ORG_PERMISSION_ROUTES
from brindle.daemon.routes_visuals import ROUTES as VISUAL_ROUTES
from brindle.daemon.routes_visuals import OrgMembersCache
from brindle.pro.local_library import KeptFolders

API_VERSION = "1.1"
REQUEST_DEADLINE = 50.0   # seconds a read request's processes get (the app waits 60)
log = logging.getLogger(__name__)


async def meta(request: Request) -> JSONResponse:
    """What the app checks before anything else: which engine and API this is."""
    from brindle import doctor, model_choice

    listening = getattr(request.app.state, "first_meta_listening_at", None)
    began = time.monotonic()
    recovery = getattr(request.app.state, "recovery", None)
    response = JSONResponse({
        "engine_version": brindle.__version__,
        "api_version": API_VERSION,
        "pid": os.getpid(),
        "db_path": str(db_path()),
        "tmux": shutil.which(doctor.mux_bin()) is not None,
        "airgap": airgap.enabled(),
        "pty_view": True,       # WS /v1/pty_view: the Windows app's WSL bridge
        "visuals": visuals.enabled(),   # the visuals capability: the app shows the feature only when on
        "plan_parts": True,              # ownership/parts routes are registered by this daemon
        "model_choice_input_terms": model_choice.input_terms(),
        "chat": chat.SUPPORTED,   # the session message box: the app shows it only when on (the chat routes send and queue)
        "resuming": getattr(request.app.state, "resuming", False),
        "recovered_at": getattr(request.app.state, "recovered_at", None),
        "recovery": recovery.progress() if recovery else None,
        # The sessions the daemon's start brings back, or brought: kept once recovery has ended.
        "recovery_sessions": recovery.brought() if recovery else [],
        "sweep_timings": sweep_timing.snapshot(),  # recent local daemon totals, in milliseconds
    })
    if listening is not None:
        request.app.state.first_meta_listening_at = None
        with debuglog.recovery_timings():
            debuglog.recovery_timing(log, "daemon first meta listener_to_handler_ms=%.1f handler_ms=%.1f",
                                     (began - listening) * 1000, (time.monotonic() - began) * 1000)
    return response


async def prioritize_recovery(request: Request) -> JSONResponse:
    """The person has opened a session recovery hasn't reached: it goes next.
    Always 200: if it has begun or none is under way, there's nothing to do."""
    recovery = getattr(request.app.state, "recovery", None)
    root = (await request.json()).get("root")
    if recovery and isinstance(root, str):
        recovery.prioritize(root)
    return JSONResponse({"ok": True})


async def viewed_session(request: Request) -> JSONResponse:
    """The app is showing session ``root``: kept on disk, so the next daemon's
    recovery brings it back first (lifecycle.record_viewed)."""
    from brindle.daemon import lifecycle

    root = (await request.json()).get("root")
    if not isinstance(root, str) or not root:
        return JSONResponse({"error": "root must be a session id"}, status_code=400)
    lifecycle.record_viewed(root)   # on the loop, a few bytes: switches land in the order they were made
    return JSONResponse({"ok": True})


async def session_attached(request: Request) -> JSONResponse:
    """The app's terminal is attached to new session ``root``'s pane, at ``at``,
    its start clicked at ``clicked`` (epoch seconds, the app's clock): the end
    of its "ready detail" line (service.sessions.note_attached). Always 200
    for a well-formed word: ``followed`` says whether the session was."""
    from brindle.db import DB
    from brindle.service import sessions as svc_sessions

    def seconds(v: object) -> bool:     # a finite number (JSON allows NaN and Infinity through Python's parser)
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return False
        try:
            return math.isfinite(float(v))
        except OverflowError:           # an integer past any float
            return False

    try:
        body = await request.json()
    except ValueError:
        body = None
    root, at, clicked = (body.get("root"), body.get("at"), body.get("clicked")) if isinstance(body, dict) else (None,) * 3
    if not isinstance(root, str) or not root or not seconds(at) or not (clicked is None or seconds(clicked)):
        return JSONResponse({"error": "root must be a session id, at and clicked epoch seconds"}, status_code=400)
    if not svc_sessions.following(root):
        return JSONResponse({"followed": False})

    def attached() -> bool:     # reads its CLI's mark: off the loop, on its own connection
        db = DB()
        try:
            return svc_sessions.note_attached(db, root, float(at), None if clicked is None else float(clicked))
        finally:
            db.conn.close()

    return JSONResponse({"followed": await asyncio.to_thread(attached)})


async def restart_engine(request: Request) -> Response:
    restart = getattr(request.app.state, "restart_for_update", None)
    if restart is None:
        return Response(status_code=404)
    return Response(status_code=202, background=BackgroundTask(restart))


async def stop_engine(request: Request) -> Response:
    """``brindle daemon stop`` where no signal reaches the daemon's handlers
    (Windows): the daemon stops as it does on SIGTERM, pausing its sessions on
    the way out (lifecycle.StopRequests). The guard has checked the token
    before this runs. A stop already under way is left as it is: the answer
    says so (``already``), and nothing is started again or cut short. The stop
    begins once the answer is written."""
    stops = getattr(request.app.state, "stop_requests", None)
    if stops is None:
        return Response(status_code=404)
    already = stops.pending()
    return JSONResponse({"stopping": True, "already": already}, status_code=202,
                        background=None if already else BackgroundTask(stops.begin))


ROUTES = [Route("/v1/meta", meta), Route("/v1/engine/restart", restart_engine, methods=["POST"]),
          Route("/v1/engine/stop", stop_engine, methods=["POST"]),
          Route("/v1/recovery/prioritize", prioritize_recovery, methods=["POST"]),
          Route("/v1/recovery/viewed", viewed_session, methods=["POST"]),
          Route("/v1/sessions/attached", session_attached, methods=["POST"]),
          *routes_read.ROUTES, *ACTIVE_PING_ROUTES, *JOB_ROUTES, *LOCAL_MODEL_ROUTES,
          WebSocketRoute("/v1/events", events), WebSocketRoute("/v1/pty_view", pty_view),
          *__import__("brindle.daemon.routes_theme", fromlist=["ROUTES"]).ROUTES, *__import__("brindle.daemon.routes_profile", fromlist=["ROUTES"]).ROUTES,*__import__("brindle.daemon.routes_media", fromlist=["ROUTES"]).ROUTES, *GOAL_ROUTES, *ACTIONS, *HOLD_ROUTES, *LAUNCH_ENV_ROUTES, *ORG_PERMISSION_ROUTES, *VISUAL_ROUTES,
          *CHAT_ROUTES, *CODING_TOOL_ROUTES]


class Deadlines:
    """ASGI middleware: each HTTP request gets REQUEST_DEADLINE seconds,
    under the app's own 60 second limit, through
    :func:`brindle.spawn.deadline`. The processes its handler starts as reads
    get only the time left, and are stopped when it runs out, when the client
    disconnects, or when the request ends or is cancelled, so no read
    outlives the request that asked for it. An action never starts past the
    deadline and is never stopped once started (brindle.spawn); a job
    (routes_actions.start_job) runs on its own thread, with no deadline."""

    def __init__(self, app: ASGIApp, seconds: float | None = None) -> None:
        self.app = app
        self.seconds = REQUEST_DEADLINE if seconds is None else seconds

    @property
    def state(self):
        """The wrapped app's state (heavy_read_lane, poller), as if unwrapped."""
        return self.app.state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with spawn.deadline(self.seconds) as dl:
            inbox: asyncio.Queue[Message] = asyncio.Queue()

            async def listen() -> None:
                # The only reader of ``receive``: the route reads ``inbox``,
                # and a disconnect (the client gave up, or the response is
                # done) stops whatever reads are still running. Once the body
                # is in, a server's receive waits for the disconnect; one that
                # answers again at once can't report it, so stop listening.
                complete = False
                while True:
                    message = await receive()
                    await inbox.put(message)
                    if message["type"] == "http.disconnect":
                        dl.stop("the client went away")
                        return
                    if complete:
                        return
                    complete = not message.get("more_body", False)

            listener = asyncio.create_task(listen())
            try:
                await self.app(scope, inbox.get, send)
            finally:
                # Ended or cancelled: a handler thread asyncio.to_thread left
                # running must not keep its reads going until the deadline.
                dl.stop("the request ended")
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)


def build_app(token: str, port: int | None = None, poller=None) -> ASGIApp:
    """The daemon's ASGI app. ``port``: its TCP port, if it listens on one
    (pages served from there count as its own Origin). ``poller``: the Pro
    status poller whose bar text and notices ``/v1/events`` relays."""
    app = Starlette(routes=ROUTES)
    app.state.poller = poller
    app.state.heavy_read_lane = routes_read.HeavyReadLane()
    app.state.local_read_lane = routes_read.LocalReadLane()
    app.state.snapshot_view = routes_read.SnapshotView()
    app.state.kept_folders = KeptFolders()
    app.state.org_members = OrgMembersCache()
    engine = Deadlines(app)
    return Guard(library_timing.DaemonTiming(engine) if library_timing.enabled() else engine, token, port)
