#!/usr/bin/env python3
"""Team chat end to end on one machine: brindle daemons against the real server code, run locally.

The journey driver of docs/design/team-chat/spec.md (sections 1, 3 and 7). Each run starts the
server repository's local backend (``scripts/brindle_local_backend.py``: the real API, an in-memory
store, a local signing key) and two brindle daemons from this checkout, each with its own
BRINDLE_HOME, all in a fresh folder with ports of their own, so separate runs never share a store,
a server or a port. Nothing reaches AWS, and ~/.brindle and the desktop app are never touched.

    uv run python scripts/team_chat_e2e.py --card f3     # one card's section
    uv run python scripts/team_chat_e2e.py --all         # z1: every section and the tests outside it
    uv run python scripts/team_chat_e2e.py --all --write-report   # the same, writing e2e-report.md

The server repository comes from BRINDLE_SERVER_REPO, by default the path in SERVER_REPO below;
its Python from BRINDLE_SERVER_PYTHON, by default the nearest ``.venv`` at or above it.

Section f3, the thin slice (Phase 0): the owner's daemon sends a message through the server; the
member's daemon gets it once, as a thin event on the local delivery socket and then a fetch by
sequence into its device cache. Sending it again with the same idempotency key adds nothing.

Each daemon pins the run's signing key in its own process, in memory, as scripts/live_two_daemons.py
does. Until f3 wires the chat link into the daemon, the launcher here starts it beside the live docs
manager and adds two routes for this driver (``/v1/team-chat-slice/...``), in the daemon's process only.

z1's one test is ``test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip`` below:
``python -m pytest scripts/team_chat_e2e.py::test_z1_...`` runs it by its node id. Each section runs
against a server of its own; then the tests of ELSEWHERE (the use cases no journey step reaches, the
browser journey among them) run once. It only reads: docs/design/team-chat/e2e-report.md is written from
such a run only by ``--all --write-report``.
It fails, never skips, when the server repository is missing or any step fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

SERVER_REPO = Path.home() / "Github/pawdelta-web/.brindle/worktrees/brindle/session-4"
LOCAL = "127.0.0.1"
PATIENCE = 60.0         # seconds a step waits for what it expects
HTTP_TIMEOUT = 30      # seconds per HTTP request
STEP = 0.2              # between looks
SERVER_STEP = 3.0       # between looks that ask the server itself (it rate-limits one address)
USERS = ("owner", "member")


class Failed(AssertionError):
    pass


def look(what: str, check: Callable[[], object], within: float = PATIENCE, step: float = STEP):
    """``check()`` every ``step`` seconds until it returns something true, or ``Failed`` after ``within``
    seconds. A check that asks the server itself takes SERVER_STEP, under its rate limit."""
    end = time.monotonic() + within
    last: Exception | None = None
    pace = threading.Event()
    while True:
        try:
            got = check()
        except (OSError, urllib.error.URLError, ValueError) as e:
            got, last = None, e
        if got:
            return got
        if time.monotonic() > end:
            raise Failed(f"{what}: not within {within:.0f}s" + (f" ({last})" if last else ""))
        pace.wait(step)


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((LOCAL, port)) == 0


def http(method: str, url: str, token: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if token:       # none: a browser's request, such as Slack's redirect back to the server (b2)
        req.add_header("Authorization", f"Bearer {token}")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, None, PATIENCE) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw.decode(errors="replace")[:300]}


# -- the server (the server repository's local backend) --------------------------------------------


def server_repo() -> Path:
    return Path(os.environ.get("BRINDLE_SERVER_REPO") or SERVER_REPO).expanduser()


def server_python(repo: Path) -> Path:
    named = os.environ.get("BRINDLE_SERVER_PYTHON")
    if named:
        return Path(named)
    for folder in (repo, *repo.parents):
        found = folder / ".venv" / "bin" / "python"
        if found.exists():
            return found
    raise Failed(f"no .venv at or above {repo}: set BRINDLE_SERVER_PYTHON")


# The local server with its per-address limit on signed-in calls (``bearer_ip``) counted per caller: in a
# local run every device is 127.0.0.1, where separate devices each have an address of their own. The
# address is still part of the key and every other limit, ``bearer_user`` among them, is the server's own.
# BRINDLE_E2E_RATE_LIMIT_SCALE, where a journey sets it, multiplies each of the server's limits.
SERVER_LAUNCHER = (
    "import contextvars, hashlib, os, runpy, sys\n"
    "import uvicorn\n"
    "caller = contextvars.ContextVar('caller', default='')\n"
    "serve = uvicorn.run\n"
    "class PerCaller:\n"
    "    def __init__(self, app):\n"
    "        self.app = app\n"
    "    async def __call__(self, scope, receive, send):\n"
    "        token = dict(scope.get('headers') or []).get(b'authorization', b'')\n"
    "        caller.set(hashlib.sha256(token).hexdigest()[:16] if token else '')\n"
    "        return await self.app(scope, receive, send)\n"
    "def run(app, **kw):\n"
    "    from backend.pro_api import routes\n"
    "    limit = routes._limit\n"
    "    scale = int(os.environ.get('BRINDLE_E2E_RATE_LIMIT_SCALE') or 1)\n"
    "    for name, (calls, window) in list(routes.LIMITS.items()):\n"
    "        routes.LIMITS[name] = (calls * scale, window)\n"
    "    try:\n"
    "        from backend.pro_api import chat\n"
    "        for name, (calls, window) in list(chat.LIMITS.items()):\n"
    "            chat.LIMITS[name] = (calls * scale, window)\n"
    "    except (ImportError, AttributeError):\n"
    "        pass\n"
    "    def per_caller(rt, name, key, limiter=None, **kw):\n"
    "        named = name == 'bearer_ip' and caller.get()\n"
    "        return limit(rt, name, f'{key}#{caller.get()}' if named else key, limiter, **kw)\n"
    "    routes._limit = per_caller\n"
    "    return serve(PerCaller(app), **kw)\n"
    "uvicorn.run = run\n"
    "sys.argv = sys.argv[1:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n")


class Server:
    def __init__(self, repo: Path, work: Path, per_caller: bool = False) -> None:
        self.repo, self.work, self.per_caller = repo, work, per_caller
        self.port = free_port()
        self.seed_path = work / "seed.json"
        self.proc: subprocess.Popen | None = None
        self.seed: dict = {}

    def start(self) -> None:
        script = self.repo / "scripts" / "brindle_local_backend.py"
        if not script.exists():
            raise Failed(f"the server repository has no {script.relative_to(self.repo)}: "
                         f"BRINDLE_SERVER_REPO={self.repo}")
        log = open(self.work / "server.log", "w")
        # l2: Team chat's files go to a folder of this run (blob_store.chat_files_from_env), as a local run may set.
        env = {**os.environ, "BRINDLE_CHAT_FILES_DIR": str(self.work / "server-files")}
        launch = ["-c", SERVER_LAUNCHER] if self.per_caller else []
        self.proc = subprocess.Popen([str(server_python(self.repo)), *launch, str(script), "--port", str(self.port),
                                      "--out", str(self.seed_path)], env=env,
                                     cwd=str(self.repo), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def ready(self) -> None:
        def up():
            if self.proc.poll() is not None:
                raise Failed(f"the local server exited ({self.proc.returncode}); see {self.work}/server.log")
            return self.seed_path.exists() and listening(self.port)

        look("the local server to start", up, 120.0)
        self.seed = json.loads(self.seed_path.read_text())

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(30)
        self.proc = None


# -- a brindle daemon ------------------------------------------------------------------------------

LAUNCHER = ("import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import team_chat_e2e\n"
            "team_chat_e2e.daemon_main(sys.argv[2:])\n")


class Daemon:
    def __init__(self, name: str, server: Server, work: Path) -> None:
        self.name, self.server, self.work = name, server, work
        self.home = work / name
        self.home.mkdir()
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.token = ""

    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BRINDLE_", "TMUX", "CLAUDE"))}
        # No server: a daemon signed in to nothing (the browser journey's tests), its credential file empty
        # and its server an address nothing answers, never the person's own sign-in or the real server.
        base = self.server.seed["base"] if self.server is not None else f"http://{LOCAL}:1"
        env.update({"BRINDLE_HOME": str(self.home), "BRINDLE_PRO_BASE_URL": base,
                    "BRINDLE_PRO_CREDENTIAL_STORE": "file", "BRINDLE_PRO_DEV": "1",
                    "BRINDLE_CACHE_DIR": str(self.home / "cache"), "PYTHONPATH": str(ROOT / "src")})
        # The checkouts here name github.com repositories: git may use no transport that leaves the machine,
        # in the daemon or its sessions. "journey" is the local stand-in (team_chat_scripted_owner).
        env["GIT_ALLOW_PROTOCOL"] = "file:journey"
        # brindle's own config folders for the CLIs (provider_homes), in this run's folder: the app's theme
        # (PUT /v1/app/theme, which the browser journey's app sends) is written there, never the person's.
        env.update({f"BRINDLE_{cli.upper()}_CONFIG_HOME": str(self.home / "config" / cli)
                    for cli in ("claude", "codex", "opencode")})
        # Before the first sign-in, onboarding uses Claude's own config location.
        env["CLAUDE_CONFIG_DIR"] = env["BRINDLE_CLAUDE_CONFIG_HOME"]
        return env

    def sign_in(self) -> None:
        got = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--sign-in",
                              str(self.server.seed_path), self.name],
                             env=self.env(), capture_output=True, text=True, check=False, cwd=str(self.home))
        if got.returncode != 0:
            raise Failed(f"{self.name}: signing in failed:\n{got.stderr[-2000:]}")

    def start(self) -> None:
        log = open(self.work / f"daemon-{self.name}.log", "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-c", LAUNCHER, str(Path(__file__).resolve().parent), str(self.server.seed_path),
             "daemon", "--no-socket", "--tcp"],
            env=self.env(), stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=str(self.home))

    def ready(self) -> None:
        info = self.home / "daemon.json"

        def up():
            if self.proc.poll() is not None:
                raise Failed(f"{self.name}'s daemon exited ({self.proc.returncode}); "
                             f"see {self.work}/daemon-{self.name}.log")
            if not info.exists():
                return None
            got = json.loads(info.read_text())
            return got if got.get("port") and got.get("pid") == self.proc.pid and listening(got["port"]) else None

        got = look(f"{self.name}'s daemon to start", up)
        self.port, self.token = got["port"], got["token"]

    def api(self, method: str, path: str, body: dict | None = None) -> dict:
        status, got = http(method, f"http://{LOCAL}:{self.port}/v1{path}", self.token, body)
        if status != 200:
            raise Failed(f"{self.name} {method} {path}: HTTP {status} {got}")
        return got

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(60)
        self.proc = None


# -- inside a daemon's process ---------------------------------------------------------------------

SLICE: dict = {}        # the seed's organization and channel, for the slice's routes


def pin(seed: dict) -> None:
    from brindle.pro import keys

    keys.PINNED_KEYS[seed["kid"]] = seed["public_key_hex"]      # this run's key, in this process only


def sign_in_main(seed_path: str, user: str) -> None:
    """Save ``user``'s seeded sign-in in this home's file store, with the entitlement for the chat's org."""
    from brindle.pro import auth
    from brindle.pro.credentials import FileStore

    seed = json.loads(Path(seed_path).read_text())
    pin(seed)
    who = seed["users"][user]
    store = FileStore()
    store.save({"access_token": who["access_token"], "refresh_token": who["refresh_token"],
                "access_expires_at": time.time() + float(who["expires_in"]), "base_url": seed["base"],
                "org_id": seed["chat"]["org"]})
    auth.refresh(auth.Client(seed["base"]), store)


def _link(request):
    """The daemon's own chat link for the signed-in account (``state.chat_link``), or None."""
    account = getattr(request.app.state, "chat_link", None)
    return getattr(account, "link", None)


def _in_server_calls() -> list[str]:
    """The daemon's threads whose stack is inside a chat server call (``ChatApi``), with the call."""
    from brindle.pro import chat_link

    names = {t.ident: t.name for t in threading.enumerate()}
    inside = []
    for ident, frame in sys._current_frames().items():
        while frame is not None:
            code = frame.f_code
            if code.co_filename == chat_link.__file__ and code.co_name == "_call" and "self" in frame.f_locals \
                    and isinstance(frame.f_locals["self"], chat_link.ChatApi):
                inside.append(f"{names.get(ident, ident)} in {code.co_name}")
                break
            frame = frame.f_back
    return inside


async def _slice_send(request):
    """A message written to the outbox and its conversation's rows sent (section 5.5), as the chat
    routes of c1 will; with ``direct``, the same body sent to the server again with no outbox, as a
    row whose first answer was lost is."""
    from starlette.responses import JSONResponse

    link, body = _link(request), await request.json()
    if link is None:
        return JSONResponse({"error": "the chat link has not started"}, 503)
    if body.get("direct"):
        reply = await asyncio.to_thread(link.api.send, SLICE["conv"],
                                        {"text": body["text"], "idempotency_key": body["key"]})
        return JSONResponse(reply)
    rows = await link.deliver(SLICE["conv"], (body["key"], "/messages", {"text": body["text"]}))
    return JSONResponse({"rows": rows})


async def _slice_state(request):
    from starlette.responses import JSONResponse

    from brindle import chat_cache
    from brindle.db import DB

    link = _link(request)

    def read() -> dict:
        db = DB()
        try:
            rows = chat_cache.messages(db, SLICE["org"], SLICE["conv"])
            return {"row": chat_cache.conv_row(db, SLICE["org"], SLICE["conv"]),
                    "messages": [{"seq": r["seq"], "id": r["id"], "text": (r["message"] or {}).get("text"),
                                  "by": (r["message"] or {}).get("by")} for r in rows]}
        finally:
            db.conn.close()

    state = await asyncio.to_thread(read)
    return JSONResponse({**state, "stats": dict(link.stats) if link else {},
                         "subscribed": sorted(link.subscribed) if link else [],
                         "live": bool(link and link.live), "off": link.off if link else None,
                         "calls": link.calls if link else 0, "in_calls": _in_server_calls()})


async def _slice_session(request):
    """Register the checkout and a model-free lead for the daemon uploader. The browser journey uses
    subagent. J2 drives native and Claude Code mail directly, standing in for their running panes."""
    from starlette.responses import JSONResponse

    from brindle import workspaces
    from brindle.db import DB, Agent

    body = await request.json()

    def make() -> str:
        from brindle import agents, wake
        from brindle.config import brindle_home

        db = DB()
        try:
            ws = workspaces.adopt_root(db, body["repo"])
            root = f"journey-{uuid.uuid4().hex[:10]}"
            provider = body.get("provider", "subagent")
            if provider in ("native", "claude"):
                # Stand in only for the missing pane. The real provider still decides delivery.
                alive = agents.is_alive
                agents.is_alive = lambda agent, panes=None: agent.id == root or alive(agent, panes)
                if provider == "claude":
                    wake._register(root)
            db.add_agent(Agent(root, ws.id, "supervisor", provider, None, "interactive", "idle", "", None,
                               time.time(), task=body.get("goal") or None, headless=int(provider == "native"),
                               transcript_path=str(brindle_home() / f"{root}.jsonl") if provider == "native" else None))
            return root
        finally:
            db.conn.close()

    return JSONResponse({"root": await asyncio.to_thread(make)})


async def _slice_turn(request):
    """Drive the model-free end of a real delivery, or hold a tool call on the session's machine."""
    from starlette.responses import JSONResponse

    from brindle import permissions, wake
    from brindle.daemon import holds
    from brindle.db import DB
    from brindle.native import supervisor
    from brindle.native.loop import NativeAgent
    from brindle.pro import session_log

    body = await request.json()
    root = body["root"]

    def step() -> dict:
        db = DB()
        try:
            agent = db.get_agent(root)
            if rid := body.get("hold"):
                if question := body.get("question"):
                    req = permissions.Request(agent.provider, "bash", "Bash", command="migrate staging", agent=root)
                    recorded = json.dumps(req.to_dict())
                    holder = holds.LocalHolder(root, rid, permissions.request_digest(recorded, None))
                    holder.about = {"tool": "Bash", "question": question}
                    until = time.time() + PATIENCE
                    if not holder.register(until, supervise_until=time.time()):
                        return {"held": False}
                    db.add_permission_request(root, rid, recorded, question, channel="hook", hold_until=until)
                hold = holds.HOLDS.held(root, rid)
                return {"held": bool(hold and not hold.answer and db.hook_permission_request(root) is not None)}
            if agent.provider == "claude":
                got = wake.take(db, agent)
                return {"frame": got[0], "senders": [m.sender_id for m in got[1]]} if got else {}
            if body.get("prompt"):
                supervisor.queue_person_message(db, root, body["prompt"])
            turn = supervisor.take_turn_input(db, root)
            if not turn:
                return {}
            loop = NativeAgent(None, None, None, "", transcript=agent.transcript_path)
            loop._user(turn.text, "turn_start", source=turn.source)
            loop._record("turn_end", reason="done", steps=0)
            return {"sender": turn.source.sender, "person": turn.person, "text": turn.text,
                    "queued": session_log.Uploader().upload_log(db, root)}
        finally:
            db.conn.close()

    return JSONResponse(await asyncio.to_thread(step))


async def _slice_verb(request):
    """A Team chat verb (brindle.chat_verbs) run for the session ``agent``, as the daemon's holds route runs it
    for the agent's own process: the session posting what its model would, with no model."""
    from starlette.responses import JSONResponse

    from brindle import chat_verbs
    from brindle.db import DB

    body = await request.json()

    def run() -> str:
        db = DB()
        try:
            return chat_verbs.run(db, body["agent"], body["verb"], body.get("args") or {})
        finally:
            db.conn.close()

    try:
        return JSONResponse({"text": await asyncio.to_thread(run)})
    except chat_verbs.VerbError as e:
        return JSONResponse({"error": str(e)}, 409)


async def _supervisor_file(request):
    """The browser journey's supervisor (UC-82): an offered session's lead, with a worktree in this daemon's home
    holding ``name`` (``content``), posts it to ``conv`` through ``team_post_message`` (chat_verbs.run, as the
    daemon's verb route runs it, past that route's check of the caller's processes: no pane runs here). With
    ``saved``, the owner chose Allow always for that file before (brindle's exact rule, as the Inbox's Allow
    always writes it), so the post goes unasked. Also posts a path outside the worktree, which is refused
    without asking. No model runs."""
    from starlette.responses import JSONResponse

    from brindle import chat_verbs, permissions
    from brindle.config import brindle_home
    from brindle.daemon.routes_chat import _account
    from brindle.db import DB, Agent, Workspace
    from brindle.pro import session_log

    body = await request.json()
    conv, name = str(body["conv"]), str(body["name"])

    def post() -> dict:
        db = DB()
        try:
            org, _sub, _link_ = _account(db)
            ident = uuid.uuid4().hex[:8]
            tree = brindle_home() / "journey-sessions" / f"sv-{ident}"
            tree.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=str(tree), check=True, capture_output=True)
            (tree / name).write_text(str(body["content"]))
            (tree.parent / f"outside-{ident}.txt").write_text("not in the worktree\n")
            ws = Workspace(f"ws-{ident}", str(tree), "work", "main", "main", None, str(tree), None, "", 0)
            db.add_workspace(ws)
            agent = f"sv-{ident}"
            db.add_agent(Agent(agent, ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
            session_log.note_offered(db, agent, org, conv)
            if body.get("saved"):
                req = permissions.attach_file(conv, name, str(tree / name), ws.path, ws.repo_root, agent)
                permissions.add_rule(*permissions.learnable_pattern(req), "allow")
            try:
                chat_verbs.run(db, agent, "team_post_message",
                               {"channel": conv, "kind": "update", "text": "x", "files": [f"../outside-{ident}.txt"]})
                refused = ""
            except chat_verbs.VerbError as e:
                refused = str(e)
            said = chat_verbs.run(db, agent, "team_post_message",
                                  {"channel": conv, "kind": "update", "text": str(body["text"]), "files": [name]})
            return {"agent": agent, "said": said, "refused": refused}
        finally:
            db.conn.close()

    try:
        return JSONResponse(await asyncio.to_thread(post))
    except (chat_verbs.VerbError, OSError, subprocess.SubprocessError) as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, 409)


def daemon_main(argv: list[str]) -> None:
    """``brindle daemon`` with this run's key pinned and the slice's routes; the chat link is the daemon's
    own (``start_chat_link`` in daemon/lifecycle.py)."""
    from starlette.routing import Route

    from brindle.daemon import app as daemon_app

    seed = json.loads(Path(argv[0]).read_text())
    pin(seed)
    SLICE.update(org=seed["chat"]["org"], conv=seed["chat"]["conv"])
    daemon_app.ROUTES.extend([
        Route("/v1/team-chat-slice/send", _slice_send, methods=["POST"]),
        Route("/v1/team-chat-slice/state", _slice_state, methods=["GET"]),
        Route("/v1/team-chat-slice/session", _slice_session, methods=["POST"]),
        Route("/v1/team-chat-slice/turn", _slice_turn, methods=["POST"]),
        Route("/v1/team-chat-slice/verb", _slice_verb, methods=["POST"]),
        Route("/v1/team-chat-slice/supervisor-file", _supervisor_file, methods=["POST"]),
    ])
    from brindle.cli import app

    app(argv[1:], prog_name="brindle")


# -- the sections ----------------------------------------------------------------------------------

REMOTE: str | None = None       # --server: the deployed server this run uses instead of a local one


def sub_of(seed: dict, user: str) -> str:
    """``user``'s id on the run's server: the local seed's ids are the people's names; a deployed server
    gives its own (team_chat_remote.py)."""
    return seed["users"][user].get("sub") or user


def email_of(seed: dict, user: str) -> str:
    return seed["users"][user].get("email") or f"{user}@example.com"


class Run:
    """One isolated run: its own folder, server, store, daemons and ports."""

    def __init__(self, keep: bool = False, per_caller: bool = False,
                 make: Callable[[str, Server, Path], Daemon] = Daemon) -> None:
        self.keep = keep
        # Resolved (macOS's /var is /private/var): a daemon's home then reads as git names a repo in it.
        self.work = Path(tempfile.mkdtemp(prefix="team-chat-e2e-")).resolve()
        if REMOTE:      # a deployed server, its people and channel made through its own API
            import team_chat_remote

            self.server = team_chat_remote.Server(REMOTE, self.work, Failed)
            make = team_chat_remote.signing_in(make)
        else:
            self.server = Server(server_repo(), self.work, per_caller)
        self.make = make        # each person's daemon (the browser journey's scripted owner, for one)
        self.daemons: dict[str, Daemon] = {}
        self.results: list[tuple[str, str, str]] = []

    def __enter__(self) -> Run:
        self.server.start()
        self.server.ready()
        for name in USERS:
            self.daemons[name] = self.make(name, self.server, self.work)
            self.daemons[name].sign_in()
            self.daemons[name].start()
        for daemon in self.daemons.values():
            daemon.ready()
        return self

    def __exit__(self, *exc) -> None:
        for daemon in self.daemons.values():
            daemon.stop()
        self.server.stop()
        if self.keep:
            print(f"kept {self.work}")
        else:
            shutil.rmtree(self.work, ignore_errors=True)

    def check(self, card: str, name: str, fn: Callable[[], str]) -> bool:
        try:
            detail = fn()
        except (Failed, OSError) as e:      # OSError: a daemon or the server went away
            self.results.append(("FAIL", f"{card}: {name}", str(e)))
            return False
        self.results.append(("PASS", f"{card}: {name}", detail or ""))
        return True


def link_state(d: Daemon) -> dict:
    return d.api("GET", "/team-chat-slice/state")


def link_settled(d: Daemon):
    """Live, subscribed, caught up to the seed channel's head, and no server call in flight."""
    s = link_state(d)
    row = s["row"] or {}
    quiet = not s["calls"] and not s["in_calls"]
    return s if s["live"] and s["subscribed"] and row.get("have", -1) >= row.get("head", 0) and quiet else None


def wait_link_settled(d: Daemon, what: str) -> dict:
    try:
        return look(f"{d.name}'s chat link to {what}", lambda: link_settled(d))
    except Failed as e:
        s = link_state(d)
        raise Failed(f"{e}; its link: live={s['live']} off={s['off']} subscribed={s['subscribed']} "
                     f"row={s['row']} calls={s['calls']} in_calls={s['in_calls']}") from None


def section_f3(run: Run) -> None:
    """J1 foundation: a message from one device reaches a second once, as a thin event plus a fetch."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    state, wait_settled = link_state, wait_link_settled

    def both_follow() -> str:
        for d in (owner, member):
            wait_settled(d, "connect, subscribe and catch up")
        return "both daemons' own links connected, subscribed to the channel and caught up"

    if not run.check("f3", "the chat links follow the channel", both_follow):
        return

    text = f"thin slice {uuid.uuid4().hex[:8]}"
    key = uuid.uuid4().hex
    sent: dict = {}

    def cached(d: Daemon, words: str):
        s = state(d)
        rows = [m for m in s["messages"] if m["text"] == words]
        return (s, rows) if rows else None

    def arrives() -> str:
        before = wait_settled(member, "settle")["stats"]
        reply = owner.api("POST", "/team-chat-slice/send", {"text": text, "key": key})
        if reply.get("rows"):
            raise Failed(f"the owner's outbox still holds {reply['rows']}")
        s, rows = look("the message to reach the member's cache", lambda: cached(member, text))
        if len(rows) != 1:
            raise Failed(f"the member's cache holds {rows} for {text!r}")
        sent["seq"] = rows[0]["seq"]
        after = wait_settled(member, "settle after the message")["stats"]
        thin, fetches = after["thin"] - before["thin"], after["fetches"] - before["fetches"]
        if (thin, fetches) != (1, 1):
            raise Failed(f"expected one thin event and one fetch, the member's link counted {thin} and {fetches}")
        sent["by"] = rows[0]["by"] or {}
        return f"seq {sent['seq']} cached once on the member's device after 1 thin event and 1 fetch"

    if not run.check("f3", "a sent message reaches the second device once (UC-01)", arrives):
        return

    def names_sender() -> str:
        by, owner_sub = sent["by"], run.server.seed["users"]["owner"].get("sub")
        if by.get("kind") != "person" or not by.get("device") or (owner_sub and by.get("sub") != owner_sub):
            raise Failed(f"the cached message does not name the owner and their device: {by}")
        return f"by {by.get('sub')} from device {str(by['device'])[:8]}…"

    run.check("f3", "the message carries the sender and their device id (UC-05)", names_sender)

    def once() -> str:
        before = wait_settled(member, "settle")["stats"]
        owner.api("POST", "/team-chat-slice/send", {"text": text, "key": key})      # a double click: one row
        again = owner.api("POST", "/team-chat-slice/send", {"text": text, "key": key, "direct": True})
        if not again.get("duplicate") or again.get("seq") != sent["seq"]:
            raise Failed(f"the server did not answer the same idempotency key as a duplicate: {again}")
        nxt = text + " (2)"
        owner.api("POST", "/team-chat-slice/send", {"text": nxt, "key": uuid.uuid4().hex})
        look("the next message to reach the member's cache", lambda: cached(member, nxt))
        s = wait_settled(member, "settle after the next message")
        seqs = [m["seq"] for m in s["messages"]]
        if seqs.count(sent["seq"]) != 1 or s["stats"]["thin"] - before["thin"] != 1:
            raise Failed(f"the repeated send changed the member's cache or link: {seqs} {s['stats']} {before}")
        return "the repeated key was one row and one message; the server answered it as a duplicate"

    if not run.check("f3", "a repeated send is applied once (UC-03)", once):
        return

    def threads_return() -> str:
        for d in (owner, member):
            s = wait_settled(d, "return from every server call")
            if s["in_calls"]:
                raise Failed(f"{d.name}'s threads are still inside chat server calls: {s['in_calls']}")
        return "no daemon thread is left inside a chat server call once the links settle"

    run.check("f3", "the daemons' worker threads return (real transport)", threads_return)


def section_c2(run: Run) -> None:
    """J1, c2: a mention reaches the person's Inbox through the existing feed with its message's place;
    reading the conversation clears its mark on the server; a mute is kept there; a mention of someone
    outside the conversation comes back with an offer to add them, and adding them tells them; the
    person's level and pause are kept on the server. Every step goes through the daemons' own chat
    routes (routes_chat.py) and the server code; the server's own view is read with the member's token."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    org, conv = seed["chat"]["org"], seed["chat"]["conv"]
    found: dict = {}

    def me(d: Daemon) -> dict:
        state = look(f"{d.name}'s chat to be on with a profile",
                     lambda: (lambda s: s if s.get("on") and (s.get("me") or {}).get("handle") else None)(d.api("GET", "/chat")))
        return state["me"]

    def server(user: str, method: str, path: str, body: dict | None = None) -> dict:
        """The server's own answer, as this driver's device of ``user`` (not the daemon's)."""
        status, got = http(method, f"{seed['base']}/orgs/{org}/chat{path}", seed["users"][user]["access_token"], body,
                           {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def send(text: str, at: str, *mentioned: dict) -> None:
        """Into the owner's outbox (202: queued), which sends it on."""
        status, got = http("POST", f"http://{LOCAL}:{owner.port}/v1/chat/conversations/{at}/messages", owner.token,
                           {"text": text, "client_id": uuid.uuid4().hex,
                            "mentions": [{"handle": m["handle"], "sub": m["sub"]} for m in mentioned]})
        if status not in (200, 202):
            raise Failed(f"owner's send to {at}: HTTP {status} {got}")

    seen: dict = {}

    def mine_on_server(user: str, at: str) -> dict:
        """The person's side of a conversation (read_seq, mentions, muted) as the server's bootstrap has it."""
        rows = server(user, "GET", "")["conversations"]
        seen["server"] = next((c for c in rows if c["conv"] == at), {})
        return seen["server"]

    def inbox_row(d: Daemon, kind: str, at: str, after: int = 0):
        rows = [i for i in d.api("GET", "/inbox") if i.get("kind") == kind and (i.get("chat") or {}).get("conv") == at
                and int((i.get("chat") or {}).get("seq") or 0) > after]
        return rows[0] if rows else None

    def conv_row(d: Daemon, at: str) -> dict:
        return next((c for c in d.api("GET", "/chat").get("conversations") or [] if c["conv"] == at), {})

    def mention_reaches_inbox() -> str:
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        found["owner"], found["member"] = me(owner), me(member)
        send(f"@{found['member']['handle']} c2 can you look at the warm-up?", conv, found["member"])
        row = look("the mention to reach the member's Inbox", lambda: inbox_row(member, "chat_mention", conv))
        chat = row["chat"]
        if chat.get("org") != org or not chat.get("seq") or row.get("design") or row.get("doc"):
            raise Failed(f"the member's chat_mention row is not the message's place: {row}")
        if (chat.get("sender") or {}).get("sub") != found["owner"]["sub"] or row.get("inbox_group") != "from_team":
            raise Failed(f"the member's chat_mention row has the wrong sender or group: {row}")
        found["seq"] = int(chat["seq"])
        return f"chat_mention for seq {found['seq']} in the member's Inbox, with org and conv, from the owner"

    if not run.check("c2", "a mention reaches the person's Inbox with its message's place (UC-26, UC-29)", mention_reaches_inbox):
        return

    def device_counts() -> str:
        # The sidebar's mark reads the device's cached count; spec.md 5.7/5.9 has it arrive as a person event
        # (a `read` with the new count), promptly: well inside the minute a reconnect's bootstrap could take.
        got = look("the member's device to count the mention", lambda: conv_row(member, conv).get("mentions"), within=20.0)
        return f"the member's cached conversation counts {got} mention(s)"

    run.check("c2", "the person's device counts the mention for the sidebar's mark (UC-60)", device_counts)

    def read_clears() -> str:
        # The app reads only what it shows: the message is in the member's cache first.
        look("the message to reach the member's cache", lambda: int(conv_row(member, conv).get("head") or 0) >= found["seq"])
        member.api("PUT", f"/chat/conversations/{conv}/read", {"seq": found["seq"]})
        row = conv_row(member, conv)
        if row.get("mentions") or int(row.get("read_seq") or 0) < found["seq"]:
            raise Failed(f"the member's cache still marks the conversation after the read: {row}")
        try:
            on_server = look("the server to take the member's read marker",
                             lambda: (lambda c: c if int(c.get("read_seq") or 0) >= found["seq"] and not c.get("mentions") else None)(
                                 mine_on_server("member", conv)), step=SERVER_STEP)
        except Failed as e:
            raise Failed(f"{e}; the server last said {seen.get('server')}") from None
        return f"read_seq {on_server['read_seq']} and no mentions on the server; the cache cleared at once"

    run.check("c2", "reading the conversation clears its mark on the server (UC-60)", read_clears)

    def mute_kept() -> str:
        member.api("PUT", f"/chat/conversations/{conv}/prefs", {"muted": True})
        if not conv_row(member, conv).get("muted"):
            raise Failed("the member's cache does not show the mute")
        try:
            look("the server to keep the member's mute", lambda: mine_on_server("member", conv).get("muted"), step=SERVER_STEP)
            member.api("PUT", f"/chat/conversations/{conv}/prefs", {"muted": False})
            look("the server to take the unmute", lambda: mine_on_server("member", conv).get("muted") is False, step=SERVER_STEP)
        except Failed as e:
            raise Failed(f"{e}; the server last said {seen.get('server')}") from None
        return "muted and unmuted: the cache at once, the server after the outbox sent it"

    run.check("c2", "a mute is kept on the server (UC-61)", mute_kept)

    def non_member_offer() -> str:
        made = owner.api("POST", "/chat/conversations", {"type": "channel", "name": f"c2-{uuid.uuid4().hex[:6]}", "visibility": "open"})
        side = made["conv"]
        look("the new channel to reach the owner's cache", lambda: conv_row(owner, side).get("type") == "channel")
        send(f"@{found['member']['handle']} come and see this", side, found["member"])

        def noticed():
            page = owner.api("GET", f"/chat/conversations/{side}/messages")
            rows = [m for m in page.get("messages") or [] if any(n.get("type") == "not_member" for n in m.get("notices") or [])]
            return rows[0] if rows else None

        message = look("the owner's message to come back with a not_member notice", noticed)
        notice = next(n for n in message["notices"] if n["type"] == "not_member")
        if notice.get("sub") != found["member"]["sub"] or notice.get("offer") != "add":
            raise Failed(f"the notice does not offer to add the member: {notice}")
        if inbox_row(member, "chat_mention", side):
            raise Failed("the member was notified of a mention in a conversation they are not in")
        owner.api("POST", f"/chat/conversations/{side}/members",
                  {"add": [{"kind": "person", "id": found["member"]["sub"]}], "notify_seq": message["seq"]})
        try:
            row = look("the added member to be told of the message", lambda: inbox_row(member, "chat_mention", side))
        except Failed as e:
            _status, feed = http("GET", f"{seed['base']}/me/inbox", seed["users"]["member"]["access_token"])
            rows = [i for i in (feed.get("items") or []) if side in json.dumps(i)]
            members = [m.get("sub") for m in server("owner", "GET", f"/conversations/{side}/members").get("members") or []]
            stored = [{k: m.get(k) for k in ("seq", "by", "mentions")}
                      for m in server("owner", "GET", f"/conversations/{side}/messages").get("messages") or []]
            raise Failed(f"{e}; on the server the member's Inbox has {rows}, the channel's members are {members} "
                         f"(member {found['member']['sub']}), its messages {stored}") from None
        if int(row["chat"]["seq"]) != message["seq"]:
            raise Failed(f"the added member was told of another message: {row}")
        return f"not_member notice offering add; added with notify_seq {message['seq']}, the member's Inbox got its mention"

    run.check("c2", "a mention of someone outside offers to add them, and adding tells them (UC-22)", non_member_offer)

    def level_and_pause() -> str:
        until = int(time.time()) + 3600
        got = member.api("PUT", "/chat/me", {"notify": "mentions", "pause_until": until})
        if got.get("notify") != "mentions" or got.get("pause_until") != until:
            raise Failed(f"the daemon's answer does not carry the level and pause: {got}")
        state = member.api("GET", "/chat")["me"]
        if state.get("notify") != "mentions" or state.get("pause_until") != until:
            raise Failed(f"GET /v1/chat does not show the level and pause: {state}")
        back = member.api("PUT", "/chat/me", {"notify": "all", "pause_until": None})
        if back.get("notify") != "all" or back.get("pause_until"):
            raise Failed(f"ending the pause did not reach the server: {back}")
        return "level 'mentions' and a pause kept on the server, then ended"

    run.check("c2", "the person's level and pause are kept on the server (UC-33, UC-62)", level_and_pause)


def section_s3(run: Run) -> None:
    """J2, s3: a supervisor session of the owner's shows in the channel's Active work on the member's daemon;
    the member's Tell is a message that mentions it, which the server keeps as a `tell`; Check status reads
    the session's log through the channel, read-only; the picker finds the session by its goal; a tag
    rename leaves the earlier message's words alone. Every read the app makes goes through the member's
    daemon (routes_chat.py) and the server code.

    This driver runs no model, so the owner's session is this driver's device of the owner's, sending what
    s2's uploader sends for a native session (status, then masked events) to the server's own routes. The
    repository is linked through the owner's daemon, from a checkout made here with an origin remote; the
    organization's `transcripts` setting is turned on by the owner, as an admin would."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    org, conv = seed["chat"]["org"], seed["chat"]["conv"]
    device = "team-chat-e2e-owner"
    session = f"s3-{uuid.uuid4().hex[:10]}"
    address = "github.com/acme/search"
    found: dict = {}

    def server(user: str, method: str, path: str, body: dict | None = None) -> dict:
        """The server's own answer, as this driver's device of ``user`` (not the daemon's)."""
        status, got = http(method, f"{seed['base']}/orgs/{org}/chat{path}", seed["users"][user]["access_token"], body,
                           {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def status(event: str, **change) -> dict:
        body = {"repo": address, "branch": "feat/cache", "tag": "cache", "goal": "Cache the search index",
                "state": "working", "conv": conv, "event": event, **change}
        return server("owner", "PUT", f"/sessions/{session}", body)

    def work_rows() -> list[dict]:
        got = member.api("GET", f"/chat/conversations/{conv}/work")
        return [dict(s, owner=p.get("handle")) for p in got.get("people") or [] for s in p.get("sessions") or []]

    def ours():
        return next((s for s in work_rows() if s.get("session") == session), None)

    def lists_session() -> str:
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        checkout = run.work / "search"
        checkout.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
            subprocess.run(["git", *args], cwd=str(checkout), check=True, capture_output=True)
        linked = owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(checkout)]})
        if address not in json.dumps(linked.get("links")):
            raise Failed(f"the channel's links do not hold {address}: {linked.get('links')}")
        settings = server("owner", "GET", "/settings")
        if not (settings.get("settings") or {}).get("transcripts"):
            server("owner", "PUT", "/settings", {"transcripts": True, "if_version": settings.get("version", 0)})
        status("start")
        row = look("the owner's session to show in the member's Active work", ours, step=SERVER_STEP)
        found["row"] = row
        if row.get("tag") != "cache" or row.get("state") != "working" or row.get("repo") != address or row.get("mine"):
            raise Failed(f"the member's Active work row is not the owner's session as sent: {row}")
        if row.get("sub") != sub_of(seed, "owner") or not row.get("device"):
            raise Failed(f"the row does not say whose session it is and on which machine (the log read needs both): {row}")
        return f"{row['owner']}.{row['tag']} working on {row['branch']} in {row['repo']}, not the member's own"

    if not run.check("s3", "Active work lists a teammate's session by repository, with tag, goal and state (UC-16, UC-86)", lists_session):
        return
    run.check("s3", "a channel whose linked repository has no sessions of the owner's answers Active work with no one "
              "working (UC-67)", lambda: s3_billing_empty(run, session))

    def tell() -> str:
        row = found["row"]
        handle = f"{row['owner']}.{row['tag']}"
        status_code, got = http("POST", f"http://{LOCAL}:{member.port}/v1/chat/conversations/{conv}/messages", member.token,
                                {"text": f"@{handle} the index moved to v2", "client_id": uuid.uuid4().hex,
                                 "mentions": [{"handle": handle, "sub": row["sub"], "session": session, "tag": row["tag"]}]})
        if status_code not in (200, 202):
            raise Failed(f"the member's Tell: HTTP {status_code} {got}")

        def kept():
            rows = server("owner", "GET", f"/conversations/{conv}/messages").get("messages") or []
            return next((m for m in rows if "index moved to v2" in json.dumps(m)), None)

        message = look("the Tell to reach the server", kept, step=SERVER_STEP)
        found["told"] = message
        if message.get("kind") != "tell" or (message.get("session") or {}).get("id") != session:
            raise Failed(f"the server did not keep the message as a tell to the session: {message}")
        return f"seq {message.get('seq')} kept as a tell to {handle}"

    run.check("s3", "Tell from a row is a message the server keeps as a tell to that session (UC-19)", tell)

    def check_status() -> str:
        events = [
            {"v": 1, "masked": 1, "seq": 1, "ts": time.time(), "type": "turn_start", "content": "Cache the search index"},
            {"v": 1, "masked": 1, "seq": 2, "ts": time.time(), "type": "assistant", "content": "Warming the cache.", "stop_reason": "end_turn"},
            {"v": 1, "masked": 1, "seq": 3, "ts": time.time(), "type": "turn_end", "reason": "done", "steps": 0},
        ]
        server("owner", "POST", f"/sessions/{session}/log", {"first": 1, "events": events, "idempotency_key": uuid.uuid4().hex})
        status("milestone", milestone="cache warmed")
        row = look("the milestone to show in the member's Active work", lambda: (lambda r: r if r and r.get("milestone") else None)(ours()),
                   step=SERVER_STEP)
        path = "/".join(urllib.parse.quote(p, safe="") for p in (row["sub"], row["device"], session))
        log = member.api("GET", f"/chat/sessions/{path}/log?via={conv}")
        said = [e.get("content") for e in log.get("events") or [] if e.get("type") == "assistant"]
        if not log.get("read_only") or "Warming the cache." not in said:
            raise Failed(f"the member's read of the log is not the session's turn, read-only: {log}")
        return f"milestone {row['milestone']!r}; the log read through #{conv[:6]}… gives the last turn, read_only"

    run.check("s3", "Check status answers from records: state, milestone and the last turn, read-only (UC-18, UC-25, UC-32)", check_status)

    def picker() -> str:
        got = member.api("GET", f"/chat/people?q=search&conv={conv}")
        rows = [p for p in got.get("people") or [] if p.get("kind") == "session" and p.get("sub") == session]
        if not rows or rows[0].get("tag") != "cache":
            raise Failed(f"the picker does not find the session by its goal: {got}")
        return f"the picker finds {rows[0].get('owner')}.{rows[0]['tag']} by 'search'"

    run.check("s3", "the picker finds a teammate's session by its goal (UC-21)", picker)

    def rename() -> str:
        server("owner", "PATCH", f"/sessions/{session}/tag", {"tag": "index"})
        look("the new tag to show in the member's Active work", lambda: (ours() or {}).get("tag") == "index", step=SERVER_STEP)
        rows = server("member", "GET", f"/conversations/{conv}/messages").get("messages") or []
        old = f"{found['row']['owner']}.cache"
        earlier = next((m for m in rows if m.get("seq") == (found.get("told") or {}).get("seq")), None)
        if not earlier or f"@{old}" not in (earlier.get("text") or "") or (earlier.get("mentions") or [{}])[0].get("handle") != old:
            raise Failed(f"the earlier message changed with the rename: {earlier}")
        status("finish", tag="index", state="finished")
        return f"renamed to index; the earlier tell still reads @{old}"

    run.check("s3", "a tag rename leaves earlier messages unchanged (UC-30)", rename)
    s3_delivery(run, work_rows)


def s3_delivery(run: Run, work_rows: Callable[[], list[dict]]) -> None:
    """J2 with real daemon-owned leads. Drive their turns without launching a model or a terminal."""
    from brindle import wake

    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    org, conv = seed["chat"]["org"], seed["chat"]["conv"]
    channel = f"/chat/conversations/{conv}"
    me = member.api("GET", "/chat")["me"]
    goal = "Migrate generation numbers"
    note = "The staging index is ready"
    asked = "Which generation should we use?"
    rid = uuid.uuid4().hex
    state: dict = {}

    def start(provider: str) -> dict:
        root = owner.api("POST", "/team-chat-slice/session",
                         {"repo": str(run.work / "search"), "provider": provider, "goal": goal})["root"]
        return look(f"{provider} lead in Active work", lambda: next(
            (s for s in work_rows() if s["session"] == root), None), step=SERVER_STEP)

    def messages(d: Daemon, root: int = 0) -> list[dict]:
        return d.api("GET", channel + (f"/threads/{root}" if root else "/messages"))["messages"]

    def send(text: str, **fields) -> None:
        code, got = http("POST", f"http://{LOCAL}:{member.port}/v1{channel}/messages", member.token,
                         {"client_id": uuid.uuid4().hex, "text": text, **fields})
        if code not in (200, 202):
            raise Failed(f"member send: HTTP {code} {got}")

    def mention(row: dict) -> dict:
        return {"handle": f"{row['owner']}.{row['tag']}", "tag": row["tag"], "sub": row["sub"], "session": row["session"]}

    def inbox(d: Daemon, kind: str, **fields):
        return next((i["chat"] for i in d.api("GET", "/inbox") if i["kind"] == kind and i.get("chat")
                     and all(i["chat"].get(k) == v for k, v in fields.items())), None)

    def turn(row: dict, **fields) -> dict:
        return owner.api("POST", "/team-chat-slice/turn", {"root": row["session"], **fields})

    def log_path() -> str:
        path = "/".join(urllib.parse.quote(row[k], safe="") for k in ("sub", "device", "session"))
        return f"/chat/sessions/{path}/log?via={conv}"

    def transcript() -> dict:
        return member.api("GET", log_path())

    def told() -> str:
        # The picker filters owner prefixes locally over the channel directory.
        people = member.api("GET", f"/chat/people?conv={conv}")["people"]
        prefix = row["owner"] + "."
        picked = next((p for p in people if p["kind"] == "session" and p.get("sub") == root
                       and p.get("owner") == row["owner"] and p.get("tag") == row["tag"]), None)
        if not picked:
            raise Failed(f"no {root} for @{prefix} in {people}")
        target = {"handle": prefix + picked["tag"], "tag": picked["tag"], "session": picked["sub"], "sub": row["sub"]}
        send(f"@{target['handle']} {note}", mentions=[target])
        msg = look("the selected supervisor's Tell", lambda: next(
            (m for m in messages(owner) if note in m["text"] and (m.get("session") or {}).get("id") == root), None))
        if msg["kind"] != "tell" or msg["by"]["sub"] != me["sub"]:
            raise Failed(f"wrong Tell: {msg}")
        state["msg"] = msg
        return f"@{prefix} selected {root}, Tell at {msg['seq']}"

    def native() -> str:
        got = look("native supervisor mail", lambda: turn(row))
        if got["person"] or got["sender"] != sender or note not in got["text"]:
            raise Failed(f"wrong native input: {got}")

        def uploaded():
            # The server creates the log on its first append, after the local turn is queued.
            code, page = http("GET", f"http://{LOCAL}:{member.port}/v1{log_path()}", member.token)
            if code == 404:
                return False
            if code != 200:
                raise Failed(f"reading the native transcript: HTTP {code} {page}")
            return any(e.get("sender") == sender and e.get("display_content") == msg["text"] for e in page["events"])

        look("the attributed note in the shared native transcript", uploaded, step=SERVER_STEP)
        return f"{sender} retained on the native turn and in its uploaded display content"

    def pass_on() -> str:
        card = look("the owner's Told Inbox card", lambda: inbox(owner, "chat_told", conv=conv, seq=msg["seq"]))
        for mode in ("information", "instruction"):
            body = {"conv": card["conv"], "seq": card["seq"]}
            if mode == "instruction":
                body.update({"as": mode, "expected_text": msg["text"]})
            owner.api("POST", f"/chat/sessions/{root}/tell", body)
            got = look(f"passed {mode}", lambda: turn(row))
            who = sender if mode == "information" else "person"
            if got["sender"] != who or got["person"] != (mode == "instruction") or note not in got["text"]:
                raise Failed(f"wrong authority for {mode}: {got}")
            look(f"channel records {mode}", lambda: any(
                p.get("as") == mode and p.get("session") == root for m in messages(member)
                if m["seq"] == msg["seq"] for p in m.get("passed", [])))
            look(f"transcript records {mode}", lambda: sum(
                e.get("sender") == who and note in e.get("content", "") for e in transcript()["events"])
                 == (2 if mode == "information" else 1), step=SERVER_STEP)
        return "the channel records each choice and only the instruction becomes the owner's word"

    def post() -> str:
        def verb(kind: str, text: str, **args) -> None:
            owner.api("POST", "/team-chat-slice/verb", {"agent": root, "verb": "team_post_message",
                      "args": {"channel": conv, "kind": kind, "text": text, **args}})

        def received(kind: str, text: str, thread: int = 0):
            return next((m for m in messages(member, thread) if m["kind"] == kind and m["text"] == text
                         and m["by"].get("session") == root and m["by"]["kind"] == "supervisor"), None)

        update = "Generation numbers are staged"
        verb("update", update)
        state["update"] = look("supervisor update", lambda: received("update", update))
        seq = state["update"]["seq"]
        verb("question", asked, thread=f"chat:{conv}:{seq}", to=[me["handle"]])
        look("supervisor question under its update", lambda: received("question", asked, seq), step=SERVER_STEP)
        return f"{root} posted update {seq} and a question in that thread"

    def chip() -> str:
        session = state["update"].get("session") or {}
        person = next((p for p in member.api("GET", f"/chat/people?conv={conv}")["people"]
                       if p["kind"] == "person" and p["sub"] == msg["by"]["sub"]), None)
        if (session.get("id"), session.get("tag"), session.get("goal"), (session.get("owner") or {}).get("handle")) != (
                root, row["tag"], goal, row["owner"]) or not person or person["handle"] != me["handle"]:
            raise Failed(f"unresolved sender: {session}, {person}")
        return f"{row['owner']}.{row['tag']} carries its goal, the Tell author resolves to @{person['handle']}"

    def answer() -> str:
        seq = state["update"]["seq"]
        card = look("the member's question card", lambda: inbox(member, "chat_question", conv=conv, root=seq))
        if not card["waiting"] or card["sender"]["sub"] != row["sub"]:
            raise Failed(f"wrong question card: {card}")
        reply = "Use generation 42"
        send(reply, root=card["root"])
        answer = look("the answer in the owner's thread", lambda: next(
            (m for m in messages(owner, seq) if m["text"] == reply), None), step=SERVER_STEP)
        got = look("the asking supervisor's answer notice", lambda: turn(row))
        ref = f"chat:{conv}:{seq}:{answer['seq']}"
        if got["person"] or got["sender"] != sender or ref not in got["text"]:
            raise Failed(f"no remote notice for {ref}: {got}")
        read = owner.api("POST", "/team-chat-slice/verb", {"agent": root, "verb": "team_read", "args": {"id": ref}})
        if reply not in read["text"]:
            raise Failed(f"team_read missed the answer: {read}")
        return f"remote notice leads the asker to {ref}"

    def permission() -> str:
        question = "Allow running the migration on staging?"
        if not turn(row, hold=rid, question=question)["held"]:
            raise Failed("the local hold was not registered")
        look("waiting on owner in Active work", lambda: any(
            s["session"] == root and s["state"] == "waiting_owner" for s in work_rows()), step=SERVER_STEP)
        card = look("the owner's permission card", lambda: inbox(owner, "permission", session=root, id=rid))

        def choices(d: Daemon) -> set[str]:
            return {c["choice"] for i in d.api("GET", "/inbox") if (i.get("permission") or {}).get("request_id") == rid
                    for c in i["permission"]["choices"]}

        if not {"allow_once", "deny"} <= choices(owner) or choices(member):
            raise Failed("the local hold's answer choices were not exclusive to its owner")
        if not card["waiting"] or inbox(member, "permission", session=root, id=rid) or not transcript()["read_only"]:
            raise Failed(f"wrong permission visibility: {card}")
        return f"{root} waits on its owner, only the owner has the pending card"

    def reserved() -> str:
        log = transcript()
        if not any(e.get("kind") == "permission_request" and e.get("id") == rid and e.get("state") == "pending"
                   and e.get("waits_on") == row["sub"] for e in log["events"]):
            raise Failed(f"missing pending request in {log}")
        code, got = http("POST", f"{seed['base']}/orgs/{org}/chat/sessions/{root}/log",
                         seed["users"]["owner"]["access_token"],
                         {"first": log["head"] + 1, "idempotency_key": uuid.uuid4().hex,
                          "events": [{"v": 1, "masked": 1, "kind": "permission_answer", "id": rid, "answer": "allow"}]},
                         {"X-Brindle-Device-Id": "team-chat-e2e-owner"})
        if code != 403 or "answer_path_reserved" not in json.dumps(got):
            raise Failed(f"off-machine answer: HTTP {code} {got}")
        if not turn(row, hold=rid)["held"] or transcript()["head"] != log["head"]:
            raise Failed("the refused answer changed the hold or the log")
        return "the server refused the answer and the local request is still held"

    def private() -> str:
        owner.api("PUT", f"/chat/sessions/{root}/private", {"private": True})
        look("the private session to leave Active work", lambda: all(
            s["session"] != root for s in work_rows()), step=SERVER_STEP)
        prompt = "Local-only generation check"
        got = turn(row, prompt=prompt)
        if not got.get("person") or prompt not in got["text"] or got["queued"]:
            raise Failed(f"private turn was not local: {got}")
        code, _ = http("GET", f"http://{LOCAL}:{member.port}/v1{log_path()}", member.token)
        if code != 404:
            raise Failed(f"expected the previously readable transcript to be deleted, got HTTP {code}")
        return "the live lead left Active work, its log was removed and a new local turn queued no events"

    def terminal() -> str:
        cli = start("claude")
        target = mention(cli)
        text = f"@{target['handle']} check the terminal index"
        send(text, mentions=[target])
        got = look("Claude Code wake delivery", lambda: turn(cli))
        lines = [line for line in got["frame"].splitlines() if text in line]
        if got["senders"] != [sender] or len(lines) != 1 or wake.remote_name(sender) not in lines[0]:
            raise Failed(f"wrong terminal delivery: {got}")
        return f"one wake message from {sender}"

    def setup() -> str:
        state["row"] = start("native")
        return state["row"]["session"]

    if not run.check("s3", "the local native lead is offered through the daemon uploader", setup):
        return
    row = state["row"]
    root = row["session"]
    if not run.check("s3", "selecting a supervisor by owner prefix sends a Tell (UC-20)", told):
        return
    msg = state["msg"]
    sender = wake.remote_sender("person", msg["by"].get("handle") or msg["by"].get("name") or me["sub"])
    run.check("s3", "a native turn retains the teammate's note and sender (UC-65)", native)
    run.check("s3", "the owner passes the Inbox note as information and as an instruction (UC-23)", pass_on)
    if run.check("s3", "a supervisor posts a typed update and a threaded question (UC-39)", post):
        run.check("s3", "channel authors resolve to a supervisor chip and a person (UC-71)", chip)
        run.check("s3", "a thread answer reaches the asking supervisor as information (UC-40)", answer)
    if run.check("s3", "a pending permission waits only on the owner (UC-24)", permission):
        run.check("s3", "a logged permission refuses an off-machine answer and stays held (UC-90)", reserved)
    run.check("s3", "a private session stops sharing its work and log (UC-69)", private)
    run.check("s3", "Claude Code receives one sender-tagged wake delivery (UC-66)", terminal)


def s3_billing_empty(run: Run, session: str) -> str:
    """UC-67: a second channel (the mock-up's `# billing`) links a repository the owner has no sessions in; its
    Active work, read through the owner's daemon from the server, has no one working in it, while #general's,
    whose repository the owner's ``session`` works in, lists that session to the same daemon at the same time.
    The app draws Active work's empty line from that answer (ActiveWork.test.tsx)."""
    owner = run.daemons["owner"]
    general = run.server.seed["chat"]["conv"]
    address = "github.com/acme/billing"
    checkout = run.work / "billing"
    checkout.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
        subprocess.run(["git", *args], cwd=str(checkout), check=True, capture_output=True)
    made = owner.api("POST", "/chat/conversations", {"type": "channel", "name": f"billing-{uuid.uuid4().hex[:6]}",
                                                      "visibility": "open", "members": []})
    linked = owner.api("PUT", f"/chat/conversations/{made['conv']}/links",
                       {"repos": [str(checkout)], "if_version": made.get("version")})
    if [link["address"] for link in linked.get("links") or []] != [address]:
        raise Failed(f"#{made.get('name')} does not link {address}: {linked.get('links')}")

    def sessions(conv: str) -> list[dict]:
        work = owner.api("GET", f"/chat/conversations/{conv}/work")
        return [s for p in work.get("people") or [] for s in p.get("sessions") or []] + list(work.get("finished") or [])

    look("the owner's session to show in #general's Active work on the owner's device",
         lambda: any(s.get("session") == session for s in sessions(general)), step=SERVER_STEP)
    listed = sessions(made["conv"])
    if listed:
        raise Failed(f"#{made['name']}'s Active work lists sessions where none works: {listed}")
    return f"#{made['name']} links {address}: no one working; #general lists the owner's session to the same daemon"


def _raw(method: str, url: str, token: str, data: bytes | None = None,
         headers: dict | None = None) -> tuple[int, bytes, dict]:
    """``http`` for bytes: a file's upload (application/octet-stream) and its download."""
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, None, PATIENCE) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def section_l2(run: Run) -> None:
    """J3, l2: a decision recorded on the owner's machine is queued for the Library and found there from the
    member's; a text file the member attaches is masked before it leaves their machine and reaches the
    owner's as masked bytes; an upload resent with its key is one file on the server; a message linking a
    Library document shows the member its title, kind and access. Every step goes through the daemons' own
    routes (routes_actions.py's /decisions, routes_chat.py) and the server code."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    org, conv = seed["chat"]["org"], seed["chat"]["conv"]
    topic = f"l2 cache store {uuid.uuid4().hex[:8]}"
    secret = "ghp_" + "Z9y8X7w6V5" * 4          # built at run time, so no scanner takes the driver for a leak
    found: dict = {}

    def library_doc(d: Daemon):
        docs = d.api("GET", "/analysis-docs").get("docs") or []
        return next((x for x in docs if topic in str(x.get("title") or "")), None)

    def decision_reaches_library() -> str:
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        checkout = run.work / "l2-search"
        checkout.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/acme/search.git"]):
            subprocess.run(["git", *args], cwd=str(checkout), check=True, capture_output=True)
        # Decisions publish only for linked repositories. Each section starts with a fresh organization.
        owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(checkout)]})
        owner.api("POST", "/decisions", {"repo": str(checkout), "topic": topic, "decision": "Use Redis for the cache",
                                         "rationale": "it is already deployed"})
        doc = look("the owner's decision to reach the Library and the member's daemon to list it",
                   lambda: library_doc(member), step=SERVER_STEP)
        found["doc"] = doc["doc_id"]
        return f"'{doc.get('title')}' ({doc['doc_id']}) listed in the member's Library"

    if not run.check("l2", "a decision recorded on one machine is found in the Library from another (UC-45)",
                     decision_reaches_library):
        return

    def attachment_masked() -> str:
        import base64

        text = f"deploy with {secret}\n".encode()
        status, staged = http("POST", f"http://{LOCAL}:{member.port}/v1/chat/conversations/{conv}/files", member.token,
                              {"name": "notes.txt", "data_base64": base64.b64encode(text).decode()})
        if status != 200 or not staged.get("masked"):
            raise Failed(f"the member's upload was not staged as masked: HTTP {status} {staged}")
        words = f"l2 notes {uuid.uuid4().hex[:6]}"
        status, got = http("POST", f"http://{LOCAL}:{member.port}/v1/chat/conversations/{conv}/messages", member.token,
                           {"text": words, "client_id": uuid.uuid4().hex, "files": [staged["file"]],
                            "library": found["doc"]})
        if status not in (200, 202):
            raise Failed(f"the member's message with the file: HTTP {status} {got}")

        def carried():
            page = owner.api("GET", f"/chat/conversations/{conv}/messages")
            return next((m for m in page.get("messages") or [] if m.get("text", "").startswith(words) and m.get("files")), None)

        try:
            message = look("the member's message to reach the owner's daemon with its file", carried)
        except Failed as e:
            pending = member.api("GET", f"/chat/conversations/{conv}/messages").get("pending")
            last = (owner.api("GET", f"/chat/conversations/{conv}/messages").get("messages") or [])[-2:]
            raise Failed(f"{e}; the member's outbox: {pending}; the owner's last messages: {last}") from None
        found["message"] = message
        file = message["files"][0]["file"]
        status, body, _ = _raw("GET", f"http://{LOCAL}:{owner.port}/v1/chat/files/{file}", owner.token)
        if status != 200:
            raise Failed(f"the owner's download of {file}: HTTP {status} {body[:300]!r}")
        if secret.encode() in body or b"deploy with" not in body:
            raise Failed(f"the downloaded file is not the masked text: {body[:200]!r}")
        return f"{file} downloaded on the owner's machine as {body.decode().strip()!r}"

    if not run.check("l2", "a text attachment is masked before it is uploaded, and downloads as sent (UC-37)",
                     attachment_masked):
        return

    def resend_is_one_file() -> str:
        import hashlib

        data = b"the same upload, sent twice\n"
        key = uuid.uuid4().hex
        query = urllib.parse.urlencode({"name": "twice.txt", "type": "text/plain",
                                        "sha256": hashlib.sha256(data).hexdigest(), "idempotency_key": key})
        ids = []
        for _ in range(2):
            status, body, _ = _raw("POST", f"{seed['base']}/orgs/{org}/chat/conversations/{conv}/files?{query}",
                                   seed["users"]["member"]["access_token"], data,
                                   {"Content-Type": "application/octet-stream",
                                    "X-Brindle-Device-Id": "team-chat-e2e-member"})
            if status != 200:
                raise Failed(f"the server's upload: HTTP {status} {body[:300]!r}")
            ids.append(json.loads(body)["file"]["id"])
        if ids[0] != ids[1]:
            raise Failed(f"an upload resent with its key made a second file: {ids}")
        return f"both sends answered with {ids[0]}"

    run.check("l2", "an upload resent with its idempotency key is one file on the server (UC-37)", resend_is_one_file)

    def library_card() -> str:
        got = member.api("GET", f"/chat/library/{found['doc']}/links")
        (link,) = got.get("links") or [None]
        if not link or link.get("doc") != found["doc"] or topic not in str(link.get("title") or ""):
            raise Failed(f"the member's Library card is not the linked document: {got}")
        if link.get("access") is not True:
            raise Failed(f"the member may read an organization document, but the card says otherwise: {link}")
        return f"'{link['title']}' ({link.get('kind')}), access {link['access']}"

    run.check("l2", "a message's Library card shows title, kind and whether the reader may open it (UC-36)",
              library_card)


def section_r2(run: Run) -> None:
    """J3, r2: a board order saved on the owner's machine is read back from the member's, with who changed it,
    and a save from the order the member read before it is refused as a conflict carrying the current one
    (UC-46); a team rule the owner writes reaches the member's machine through the org library (UC-55). Every
    step goes through the daemons' own routes (routes_chat.py) and the server code."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    conv = seed["chat"]["conv"]
    ids = [f"r2-{uuid.uuid4().hex[:6]}" for _ in range(3)]

    def order_shared() -> str:
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        before = member.api("GET", f"/chat/conversations/{conv}/order")
        saved = owner.api("PUT", f"/chat/conversations/{conv}/order",
                          {"columns": {"drafting": [], "in_review": [], "approved": ids}, "version": before.get("version") or 0})
        got = member.api("GET", f"/chat/conversations/{conv}/order")
        if (got.get("columns") or {}).get("approved") != ids or got.get("version") != saved.get("version"):
            raise Failed(f"the member read another order: {got}, the owner saved {saved}")
        status, refused = http("PUT", f"http://{LOCAL}:{member.port}/v1/chat/conversations/{conv}/order", member.token,
                               {"columns": {"approved": list(reversed(ids))}, "version": before.get("version") or 0})
        current = ((refused.get("error") or {}).get("order") or {}).get("columns") or {}
        if status != 409 or current.get("approved") != ids:
            raise Failed(f"a save from a stale version was not refused with the current order: HTTP {status} {refused}")
        return f"order v{got.get('version')} read by the member, changed by {got.get('changed_by')}; a stale save got 409"

    run.check("r2", "a board order saved on one machine is read on another, and a stale save is refused (UC-46)",
              order_shared)

    name = f"r2-rule-{uuid.uuid4().hex[:6]}"

    def rule_reaches_member() -> str:
        text = "Set a timeout on every outbound HTTP call."
        status, got = http("PUT", f"http://{LOCAL}:{owner.port}/v1/chat/rules/{name}", owner.token,
                           {"text": text, "scope": {"kind": "org"}})
        if status != 200:
            raise Failed(f"the owner's team rule was not saved: HTTP {status} {got}")
        rule = look("the member's daemon to list the owner's team rule",
                    lambda: next((r for r in member.api("GET", "/chat/rules").get("rules") or [] if r.get("name") == name), None),
                    step=SERVER_STEP)
        if rule.get("text") != text:
            raise Failed(f"the member reads another rule: {rule}")
        owner.api("DELETE", f"/chat/rules/{name}")
        return f"team rule {name} listed on the member's machine"

    run.check("r2", "a team rule written on one machine reaches another through the org library (UC-55)",
              rule_reaches_member)


def section_a3(run: Run) -> None:
    """J4, a3: an admin registers an outside agent through the owner's daemon (its token shown once);
    the agent, with that token, asks a member for work in a channel it may use; the request reaches the
    member's Inbox and the member's daemon lists it with Accept and Reject; rejecting it with a reason
    settles it on the server; revoking the agent stops its token. Accepting starts a real session under
    the restricted preset, so it is covered by tests/test_work_requests.py rather than here: a run must
    not launch a coding agent."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    org, conv = seed["chat"]["org"], seed["chat"]["conv"]
    found: dict = {}

    def server(user: str, method: str, path: str, body: dict | None = None) -> dict:
        status, got = http(method, f"{seed['base']}/orgs/{org}/chat{path}", seed["users"][user]["access_token"], body,
                           {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def agent_tool(tool: str, body: dict) -> tuple[int, dict]:
        return http("POST", f"{seed['base']}/chat/agent/{tool}", found["token"], body)

    def register() -> str:
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        got = server("owner", "GET", "/settings")
        found["settings"] = server("owner", "PUT", "/settings", {"outside_agents": True, "if_version": got["version"]})
        made = owner.api("POST", "/chat/agents", {"name": "planner-bot", "grants": {
            "channels": [conv], "chat": True, "work_requests": True, "library": "none", "rules": "none", "learnings": "none"}})
        if not made.get("token") or not made.get("agent"):
            raise Failed(f"registering gave no agent or token: {made}")
        found["agent"], found["token"] = made["agent"], made["token"]
        listed = owner.api("GET", "/chat/agents")["agents"]
        mine = next((a for a in listed if a["agent"] == made["agent"]), None)
        if mine is None or mine.get("token"):
            raise Failed(f"the agent is not listed, or its token is shown again: {mine}")
        return f"agent {made['agent']} registered through the owner's daemon; its token shown once"

    if not run.check("a3", "an admin registers an outside agent with its grants (UC-68, UC-81)", register):
        return

    def ask(handle: str) -> tuple[int, dict]:
        return agent_tool("send_work_request", {
            "to": handle, "channel": conv, "title": "Add a changelog entry", "text": "Please add an entry for 0.7.",
            "idempotency_key": uuid.uuid4().hex})

    def off_refuses() -> str:
        found["handle"] = look("the member's handle", lambda: ((member.api("GET", "/chat").get("me") or {}).get("handle")))
        status, got = ask(found["handle"])
        if status != 403:
            raise Failed(f"with work requests off, the agent's request was not refused: HTTP {status} {got}")
        if any(r.get("kind") == "chat_work_request" for r in member.api("GET", "/inbox")):
            raise Failed("a refused request reached the member's Inbox")
        server("owner", "PUT", "/settings", {"agent_work_requests": True, "if_version": found["settings"]["version"]})
        return f"refused with HTTP {status} ({got.get('error')}); then switched on"

    if not run.check("a3", "with the work-requests setting off, an agent's request is refused (UC-91)", off_refuses):
        return

    def request_reaches_member() -> str:
        status, got = ask(found["handle"])
        if status != 200:
            raise Failed(f"the agent's send_work_request: HTTP {status} {got}")
        found["request"] = got["request"]["id"].removeprefix("request:")

        def listed():
            rows = member.api("GET", "/chat/requests?role=assignee")["requests"]
            return next((r for r in rows if r["request"] == found["request"]), None)

        row = look("the member's daemon to list the request", listed, step=SERVER_STEP)
        if row.get("mine") != "assignee" or sorted(row.get("actions") or []) != ["accept", "reject"]:
            raise Failed(f"the member's listing does not offer Accept and Reject: {row}")
        if (row.get("from") or {}).get("kind") != "agent":
            raise Failed(f"the request is not from the agent: {row}")
        item = look("the request to reach the member's Inbox", lambda: next(
            (i for i in member.api("GET", "/inbox") if i.get("kind") == "chat_work_request"
             and (i.get("chat") or {}).get("request") == found["request"]), None), step=SERVER_STEP)
        return f"request {found['request']} listed for the member with accept and reject; Inbox row {item.get('item_key')}"

    if not run.check("a3", "an outside agent's work request reaches the member with Accept and Reject (UC-31, UC-91)",
                     request_reaches_member):
        return

    def reject_settles() -> str:
        status, got = http("POST", f"http://{LOCAL}:{member.port}/v1/chat/requests/{found['request']}/act", member.token,
                           {"action": "reject", "expect": "submitted", "reason": "Not this sprint"})
        if status not in (200, 202):
            raise Failed(f"the member's reject: HTTP {status} {got}")
        def on_server_now() -> dict:
            return server("member", "GET", f"/requests/{found['request']}").get("request") or {}

        state = (got.get("request") or {}).get("state")
        if got.get("pending"):
            state = look("the reject to reach the server", lambda: (lambda r: r if r.get("state") == "rejected" else None)(
                on_server_now()), step=SERVER_STEP)["state"]
        on_server = on_server_now()
        if state != "rejected" or on_server.get("state") != "rejected":
            raise Failed(f"the request is not rejected: the daemon said {got}, the server {on_server}")
        said = [e for e in on_server.get("exchange") or [] if e.get("text") == "Not this sprint"]
        if not said:
            raise Failed(f"the reason is not in the request's exchange: {on_server.get('exchange')}")
        return "rejected through the member's daemon; the server holds the state and the reason"

    run.check("a3", "rejecting a work request sends the reason (UC-42)", reject_settles)

    def revoke_stops_token() -> str:
        owner.api("DELETE", f"/chat/agents/{found['agent']}")
        status, got = agent_tool("request_status", {"id": f"request:{found['request']}"})
        if status not in (401, 403):
            raise Failed(f"the revoked agent's token still works: HTTP {status} {got}")
        return f"revoked; the agent's token answers HTTP {status}"

    run.check("a3", "revoking an outside agent stops its token (UC-68)", revoke_stops_token)


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _slack_continue(base: str, url: str) -> tuple[str, str]:
    """The person's browser at brindle's confirmation page: open it and press Continue, which sends them to
    Slack. Gives Slack's address and the attempt's cookie, which the callback needs."""
    parts = urllib.parse.urlsplit(url)
    local = base + parts.path.split("/api/brindle/v1", 1)[1] + "?" + parts.query
    with urllib.request.urlopen(local, timeout=HTTP_TIMEOUT):
        pass
    post = urllib.request.Request(local, data=b"", method="POST",
                                  headers={"Origin": f"{parts.scheme}://{parts.netloc}"})
    try:
        urllib.request.build_opener(_Stay).open(post, timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as e:
        if e.code == 303:
            return e.headers["Location"], e.headers["Set-Cookie"].split(";")[0]
        raise Failed(f"Continue on the confirmation page: HTTP {e.code}") from e
    raise Failed("Continue on the confirmation page did not redirect to Slack")


def _slack_signed(secret: str, payload: dict) -> tuple[bytes, dict]:
    """A body and Slack's v0 signature headers for it (HMAC-SHA256 over "v0:<timestamp>:<body>")."""
    import hashlib
    import hmac

    body = json.dumps(payload).encode()
    stamp = str(int(time.time()))
    signature = "v0=" + hmac.new(secret.encode(), b"v0:" + stamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    return body, {"X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": signature, "Content-Type": "application/json"}


def section_b2(run: Run) -> None:
    """J5, b2: the owner connects the organization's fake Slack workspace from the daemon's Slack routes and
    finishes Slack's sign-in as the browser would; links the seed channel, which both devices then show
    linked; the member links their own Slack user; a message written in Slack reaches the member's device
    under their name, tagged via Slack; unlinking clears the mark; disconnecting leaves Slack unconnected.
    The fake workspace is the local backend's (seed["slack"]; decisions.md D-66)."""
    owner, member = run.daemons["owner"], run.daemons["member"]
    seed = run.server.seed
    conv = seed["chat"]["conv"]
    fake = seed.get("slack") if isinstance(seed.get("slack"), dict) else None
    channel = "C0E2ESLACK"
    found: dict = {}

    def conv_row(d: Daemon) -> dict:
        return next((c for c in d.api("GET", "/chat").get("conversations") or [] if c["conv"] == conv), {})

    def finish_sign_in(url: str, callback: str, code: str) -> dict:
        """The browser's part: confirm, then Slack's redirect back with its address's state and a code."""
        url, cookie = _slack_continue(seed["base"], url)
        if not url.startswith("https://slack.com/"):
            raise Failed(f"the confirmation page did not send the browser to Slack: {url}")
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("state", [""])[0]
        query = urllib.parse.urlencode({"code": code, "state": state})
        req = urllib.request.Request(f"{seed['base']}{callback}?{query}", headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                got = json.load(resp)
        except urllib.error.HTTPError as e:
            raise Failed(f"the server's {callback}: HTTP {e.code} {e.read()[:300]!r}") from e
        return got

    def connects() -> str:
        if fake is None:
            raise Failed("the local backend's seed has no fake Slack workspace (seed['slack']; decisions.md D-66): "
                         "nothing can be connected, linked or sent from Slack")
        for d in (owner, member):
            wait_link_settled(d, "connect, subscribe and catch up")
        started = owner.api("POST", "/chat/slack/connect")
        if not started.get("url", "").startswith("https://"):
            raise Failed(f"connecting did not answer an address to open: {started}")
        finish_sign_in(started["url"], "/chat/slack/oauth/callback", "e2e-install")
        state = owner.api("GET", "/chat/slack")
        if not state.get("connected") or (state.get("team") or {}).get("id") != fake["team"]:
            raise Failed(f"the daemon's Slack read does not show the workspace connected: {state}")
        return f"connected to the fake workspace {fake['team']} ({(state.get('team') or {}).get('name')})"

    if not run.check("b2", "the Slack card connects the workspace (UC-64)", connects):
        return

    def links() -> str:
        got = owner.api("PUT", f"/chat/conversations/{conv}/slack", {"slack_channel": channel})
        if not got.get("slack") or (got.get("slack_channel") or {}).get("id") != channel:
            raise Failed(f"the link's answer does not mark the channel: {got}")
        if not conv_row(owner).get("slack"):
            raise Failed("the owner's cached channel is not marked linked")
        look("the member's device to show the channel linked", lambda: conv_row(member).get("slack"))
        return f"{conv} linked to Slack {channel}; both devices show the mark"

    if not run.check("b2", "a linked channel is marked on every device (UC-63, UC-64)", links):
        return

    def user_links() -> str:
        started = member.api("POST", "/chat/slack/users/link")
        finish_sign_in(started.get("url", ""), "/chat/slack/users/callback", fake["user_code"])
        if not member.api("GET", "/chat/slack").get("user_linked"):
            raise Failed("the member's Slack user is not shown linked")
        found["me"] = member.api("GET", "/chat").get("me") or {}
        return f"the member's Slack user {fake['slack_user']} is linked"

    if not run.check("b2", "a member links their own Slack user", user_links):
        return

    def from_slack() -> str:
        text = f"from slack {uuid.uuid4().hex[:8]}"
        body, headers = _slack_signed(fake["signing_secret"], {
            "type": "event_callback", "team_id": fake["team"], "event_id": f"Ev{uuid.uuid4().hex[:12]}",
            "event": {"type": "message", "channel": channel, "user": fake["slack_user"], "text": text,
                      "ts": f"{time.time():.6f}"}})
        req = urllib.request.Request(f"{seed['base']}/chat/slack/events", data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, None, PATIENCE) as resp:
            if resp.status != 200:
                raise Failed(f"the server refused Slack's event: HTTP {resp.status}")

        def arrived():
            page = member.api("GET", f"/chat/conversations/{conv}/messages")
            return next((m for m in page.get("messages") or [] if m.get("text") == text), None)

        got = look("the message from Slack to reach the member's device", arrived)
        by, me = got.get("by") or {}, found["me"]
        if got.get("via") != "slack" or by.get("sub") != me.get("sub"):
            raise Failed(f"the message is not the member's, via Slack: {got}")
        if not by.get("name") and not by.get("handle"):
            raise Failed(f"the message from Slack carries no name to show it under: {by}")
        return f"seq {got['seq']} on the member's device, by {by.get('name') or by.get('handle')}, via Slack"

    run.check("b2", "a message from Slack shows under the person's name, via Slack (UC-63)", from_slack)

    def unlinks() -> str:
        got = owner.api("DELETE", f"/chat/conversations/{conv}/slack")
        if got.get("slack"):
            raise Failed(f"the unlink's answer still marks the channel: {got}")
        look("the member's device to clear the mark", lambda: not conv_row(member).get("slack"))
        return "unlinked; the mark is gone on both devices"

    run.check("b2", "unlinking a channel clears its mark (UC-63)", unlinks)

    def disconnects() -> str:
        if not owner.api("DELETE", "/chat/slack").get("disconnected"):
            raise Failed("the server did not answer the disconnect")
        if owner.api("GET", "/chat/slack").get("connected"):
            raise Failed("Slack still reads as connected after the disconnect")
        return "disconnected; the daemon's Slack read says so"

    run.check("b2", "the Slack card disconnects the workspace (UC-64)", disconnects)


SECTIONS: dict[str, Callable[[Run], None]] = {
    "f3": section_f3, "c2": section_c2, "s3": section_s3, "l2": section_l2, "r2": section_r2,
    "a3": section_a3, "b2": section_b2,
}


# -- c1: the chat screens' server half (UC-10, UC-11, UC-12, UC-35, UC-70) and l2's add control (UC-38) -------


class C1:
    """What section c1's steps share: the run, the seed's org, and the server's own answers for a person."""

    def __init__(self, run: Run) -> None:
        self.run, self.seed = run, run.server.seed
        self.owner, self.member = run.daemons["owner"], run.daemons["member"]
        self.org, self.general = self.seed["chat"]["org"], self.seed["chat"]["conv"]
        self.found: dict = {}

    def call(self, user: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        """The server's answer to ``user`` (this driver's device of theirs) at ``path`` under the API base."""
        return http(method, f"{self.seed['base']}{path}", self.seed["users"][user]["access_token"], body,
                    {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})

    def server(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        status, got = self.call(user, method, path, body)
        if status != 200:
            raise Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def reads(self, user: str, conv: str) -> tuple[int, list[str]]:
        """Whether ``user`` may read ``conv`` on the server, and the texts they get."""
        status, got = self.call(user, "GET", f"/orgs/{self.org}/chat/conversations/{conv}/messages")
        return status, [m.get("text") or "" for m in got.get("messages") or []] if status == 200 else []

    def checkout(self, name: str, address: str) -> Path:
        """A local repository whose origin is ``https://<address>.git``, as a project of this machine."""
        path = self.run.work / f"c1-{name}"
        path.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
            subprocess.run(["git", *args], cwd=str(path), check=True, capture_output=True)
        return path

    def row(self, d: Daemon, conv: str) -> dict:
        return next((c for c in d.api("GET", "/chat").get("conversations") or [] if c["conv"] == conv), {})

    def joined(self, d: Daemon, conv: dict) -> dict:
        """``conv`` (a create's answer) once ``d``, a member who did not create it, has it: such a daemon caches
        a conversation when the server's member event arrives (its creator's caches it from the create reply)."""
        return look(f"{d.name}'s device to have {conv.get('name') or conv['conv']}",
                    lambda: self.row(d, conv["conv"]), step=SERVER_STEP)

    def send(self, d: Daemon, conv: str, text: str, **extra) -> None:
        """Into ``d``'s outbox (202: queued), which sends it on."""
        status, got = http("POST", f"http://{LOCAL}:{d.port}/v1/chat/conversations/{conv}/messages", d.token,
                           {"text": text, "client_id": uuid.uuid4().hex, **extra})
        if status not in (200, 202):
            raise Failed(f"{d.name}'s send to {conv}: HTTP {status} {got}")

    def cached(self, d: Daemon, conv: str, text: str):
        page = d.api("GET", f"/chat/conversations/{conv}/messages")
        return next((m for m in page.get("messages") or [] if m.get("text") == text), None)


def c1_third_person(c: C1) -> str:
    """The seed's third person (`outsider`) joins the organization through the server's own invite: someone in
    it and in none of its conversations, as the spec's Jon is."""
    for d in (c.owner, c.member):
        wait_link_settled(d, "connect, subscribe and catch up")
    invite = c.server("owner", "POST", f"/orgs/{c.org}/invites", {"email": email_of(c.seed, "outsider")})
    c.server("outsider", "POST", "/invites/accept", {"invite_code": invite["invite_code"]})
    status, texts = c.reads("outsider", c.general)
    if status == 200:
        raise Failed(f"the new member reads #general without being added to it: {texts}")
    return f"outsider joined the organization; #general answers them HTTP {status}"


def c1_header_links(c: C1) -> str:
    """UC-10: the channel's links are a root address and its repositories, on every member's device; a message
    reaches every member in full."""
    roots = [str(c.checkout(n, f"github.com/acme-search/{n}")) for n in ("search", "search-ui")]
    linked = c.owner.api("PUT", f"/chat/conversations/{c.general}/links", {"repos": roots})
    want = {"github.com/acme-search/search", "github.com/acme-search/search-ui"}
    if {link["address"] for link in linked.get("links") or []} != want:
        raise Failed(f"the owner's links answer is not the two repositories: {linked.get('links')}")
    got = look("the member's device to show the channel's links",
               lambda: (lambda r: r if {link["address"] for link in r.get("links") or []} == want else None)(c.row(c.member, c.general)),
               step=SERVER_STEP)
    owners = {a.rpartition("/")[0] for a in want}
    header = f"{owners.pop()} · " + ", ".join(sorted(a.rpartition("/")[2] for a in want))
    text = "c1 " + "the whole of a long message, every word of it, " * 12 + uuid.uuid4().hex[:6]
    c.send(c.owner, c.general, text)
    look("the member's device to hold the owner's message in full", lambda: c.cached(c.member, c.general, text))
    return f"the member's #{got.get('name')} links {sorted(want)} (header: {header!r}); a {len(text)}-character message arrived whole"


def c1_create_channel(c: C1) -> str:
    """UC-11: a private channel with a name and a first member, created through the owner's daemon; its member
    has it, the organization's other people cannot read it."""
    name = f"c1-{uuid.uuid4().hex[:6]}"
    made = c.owner.api("POST", "/chat/conversations", {"type": "channel", "name": name, "visibility": "private",
                                                        "members": [{"kind": "person", "id": sub_of(c.seed, "member")}]})
    if made.get("type") != "channel" or made.get("visibility") != "private" or made.get("name") != name:
        raise Failed(f"the owner's daemon answered another conversation: {made}")
    c.found["private"] = made["conv"]
    c.joined(c.member, made)
    members = sorted(m["sub"] for m in c.owner.api("GET", f"/chat/conversations/{made['conv']}/members")["members"])
    if members != sorted([sub_of(c.seed, "member"), sub_of(c.seed, "owner")]):
        raise Failed(f"the channel's members are {members}, not the creator and the member named")
    status, _ = c.reads("outsider", made["conv"])
    if status != 404:
        raise Failed(f"someone not in the private channel got HTTP {status} reading it")
    return f"#{name} (private) with {members}; on the member's device; 404 to the organization's third person"


def c1_members_add(c: C1) -> str:
    """UC-12: from Members, a member who did not create the channel adds a person, then a team; each person
    added reads the channel."""
    conv = c.found["private"]
    text = f"c1 before anyone was added {uuid.uuid4().hex[:6]}"
    c.send(c.owner, conv, text)
    look("the owner's message to reach the member's device", lambda: c.cached(c.member, conv, text))
    outsider = sub_of(c.seed, "outsider")
    added = c.member.api("POST", f"/chat/conversations/{conv}/members", {"add": [{"kind": "person", "id": outsider}]})
    if outsider not in [m["sub"] for m in added["members"]]:
        raise Failed(f"the member's add does not list the person added: {added}")
    status, texts = c.reads("outsider", conv)
    if status != 200 or text not in texts:
        raise Failed(f"the person added reads HTTP {status} {texts}")
    # A team: the organization's grouping, with the third person in it (set up by the admin), found by the
    # member in their own picker (the daemon's people route) and added to a channel the person is not in.
    name = f"c1 search {uuid.uuid4().hex[:4]}"
    team = c.server("owner", "POST", f"/orgs/{c.org}/teams", {"name": name})
    c.server("owner", "PUT", f"/orgs/{c.org}/members/{outsider}/team",
             {"team": team.get("team_id") or team.get("id") or (team.get("team") or {}).get("id")})
    offered = [p for p in c.member.api("GET", f"/chat/people?q={urllib.parse.quote(name)}&conv={conv}")["people"]
               if p.get("kind") == "team"]
    if [(p.get("name"), p.get("size")) for p in offered] != [(name, 1)]:
        raise Failed(f"the member's picker does not offer the team with its one person: {offered}")
    team_id = offered[0]["sub"]
    other = c.owner.api("POST", "/chat/conversations", {"type": "channel", "name": f"c1-team-{uuid.uuid4().hex[:4]}",
                                                         "visibility": "private",
                                                         "members": [{"kind": "person", "id": sub_of(c.seed, "member")}]})
    if c.reads("outsider", other["conv"])[0] != 404:
        raise Failed("the third person reads a private channel before their team is added")
    c.joined(c.member, other)
    added = c.member.api("POST", f"/chat/conversations/{other['conv']}/members", {"add": [{"kind": "team", "id": team_id}]})
    if outsider not in [m["sub"] for m in added["members"]]:
        raise Failed(f"adding the team did not add its member: {added}")
    status, _ = c.reads("outsider", other["conv"])
    if status != 200:
        raise Failed(f"the team's member reads HTTP {status} after the team was added")
    return f"the member added a person to #{conv[:6]}… and team {team_id} to #{other['conv'][:6]}…; each reads it"


def c1_direct(c: C1) -> str:
    """UC-35: a direct conversation and a group one: only their people read them, an organization admin included;
    a direct conversation's people are fixed, so a third person makes a new group conversation."""
    owner, member, outsider = (sub_of(c.seed, user) for user in ("owner", "member", "outsider"))
    dm = c.owner.api("POST", "/chat/conversations", {"type": "dm", "members": [{"kind": "person", "id": member}]})
    if dm.get("type") != "dm":
        raise Failed(f"the owner's daemon answered another conversation: {dm}")
    text = f"c1 just us {uuid.uuid4().hex[:6]}"
    c.send(c.owner, dm["conv"], text)              # at once: the owner's daemon cached the conversation it made
    c.joined(c.member, dm)
    look("the direct message to reach the member's device", lambda: c.cached(c.member, dm["conv"], text))
    if c.reads("outsider", dm["conv"])[0] != 404:
        raise Failed("someone outside the direct conversation reads it")
    refused, got = http("POST", f"http://{LOCAL}:{c.owner.port}/v1/chat/conversations/{dm['conv']}/members", c.owner.token,
                        {"add": [{"kind": "person", "id": outsider}]})
    if refused == 200:
        raise Failed(f"a direct conversation took a third person in place: {got}")
    group = c.owner.api("POST", "/chat/conversations", {"type": "dm", "members": [
        {"kind": "person", "id": member}, {"kind": "person", "id": outsider}]})
    if group.get("conv") == dm["conv"] or group.get("type") != "dm":
        raise Failed(f"adding a third person did not make a group conversation of its own: {group}")
    people = sorted(m["sub"] for m in c.owner.api("GET", f"/chat/conversations/{group['conv']}/members")["members"])
    if people != sorted([member, outsider, owner]) or c.reads("outsider", group["conv"])[0] != 200:
        raise Failed(f"the group conversation's people are {people}")
    # The owner is the organization's admin: a direct conversation between two others is closed to them too.
    theirs = c.member.api("POST", "/chat/conversations", {"type": "dm", "members": [{"kind": "person", "id": outsider}]})
    status, _ = c.reads("owner", theirs["conv"])
    if status != 404:
        raise Failed(f"the organization's admin reads a direct conversation they are not in: HTTP {status}")
    return (f"direct {dm['conv'][:6]}… for 2 (adding to it answered HTTP {refused}), "
            f"group {group['conv'][:6]}… for {people}; the admin gets 404 on one they are not in")


def c1_suggested(c: C1) -> str:
    """UC-70: a project under a root address no channel links has no channel until someone accepts the card;
    accepting is the app's create then link (CreateChannel with `suggested`), and every member then has it."""
    address = "github.com/acme-search/search-infra"
    root = c.checkout("search-infra", address)

    def linking():
        rows = c.owner.api("GET", "/chat").get("conversations") or []
        return [r["conv"] for r in rows if address in [link["address"] for link in r.get("links") or []]]

    if linking():
        raise Failed(f"a channel links {address} before anyone accepted: {linking()}")
    made = c.owner.api("POST", "/chat/conversations", {"type": "channel", "name": "search-infra", "visibility": "open", "members": []})
    linked = c.owner.api("PUT", f"/chat/conversations/{made['conv']}/links", {"repos": [str(root)], "if_version": made.get("version")})
    if [link["address"] for link in linked.get("links") or []] != [address]:
        raise Failed(f"the accepted channel does not link the project: {linked.get('links')}")
    look(f"the accepted channel, and only it, to link {address} on the owner's device",
         lambda: linking() == [made["conv"]], step=SERVER_STEP)
    return f"no channel linked {address} until accepted; then #search-infra links it"


def c1_library_link(c: C1) -> str:
    """UC-38: a message the composer's add control linked to a Library document carries it, with its title, to
    every member's device."""
    topic = f"c1 cache plan {uuid.uuid4().hex[:8]}"
    root = c.checkout("library", "github.com/acme-search/search-lib")
    c.owner.api("PUT", f"/chat/conversations/{c.general}/links", {"repos": [str(root)]})
    c.owner.api("POST", "/decisions", {"repo": str(root), "topic": topic, "decision": "Keep the cache in Redis",
                                       "rationale": "it is deployed"})
    doc = look("the owner's decision to reach the Library from the member's daemon",
               lambda: next((x for x in c.member.api("GET", "/analysis-docs").get("docs") or []
                             if topic in str(x.get("title") or "")), None), step=SERVER_STEP)
    text = f"c1 the plan for the cache {uuid.uuid4().hex[:6]}"
    c.send(c.member, c.general, text, library=doc["doc_id"])
    message = look("the member's message to reach the owner's device with its Library link",
                   lambda: (lambda m: m if m and m.get("library") else None)(c.cached(c.owner, c.general, text)))
    (link,) = message["library"]
    if link.get("doc") != doc["doc_id"] or topic not in str(link.get("title") or ""):
        raise Failed(f"the message's Library link is not the document linked: {link}")
    return f"the owner's device shows the message linking '{link.get('title')}' ({link.get('kind')})"


def section_c1(run: Run) -> None:
    """J1, c1 (and l2's add control): creating a channel, Members, direct and group conversations, the channel
    header's links and the suggested channel, through the daemons' own chat routes (routes_chat.py) and the
    server code; the server's own answer is read as each person to say who may read what."""
    c = C1(run)
    if not run.check("c1", "a third person joins the organization, outside every conversation", lambda: c1_third_person(c)):
        return
    run.check("c1", "a channel's header links a root address and its repositories, and members read every message in full (UC-10)",
              lambda: c1_header_links(c))
    if run.check("c1", "the create control makes a private channel with its name and members (UC-11)", lambda: c1_create_channel(c)):
        run.check("c1", "any member adds a person or a team from Members, and they read the channel (UC-12)",
                  lambda: c1_members_add(c))
    run.check("c1", "direct and group conversations are read only by their people, an admin included (UC-35)",
              lambda: c1_direct(c))
    run.check("c1", "a suggested channel exists only once accepted, and links its project (UC-70)", lambda: c1_suggested(c))
    run.check("c1", "the composer's add control links a Library document into a message (UC-38)", lambda: c1_library_link(c))


SECTIONS["c1"] = section_c1


# -- rq: requests and proposals (UC-43, UC-44, UC-49, UC-84, UC-85) -----------------------------------------


class Rq:
    """What section rq's steps share: the run, the seed's org and channel, and an outside agent with its token,
    reached as its own client reaches it (the agent tools and the A2A surface, server.md)."""

    def __init__(self, run: Run) -> None:
        self.run, self.seed = run, run.server.seed
        self.owner, self.member = run.daemons["owner"], run.daemons["member"]
        self.org, self.conv = self.seed["chat"]["org"], self.seed["chat"]["conv"]
        self.token = ""
        self.me: dict = {}

    def server(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        status, got = http(method, f"{self.seed['base']}/orgs/{self.org}/chat{path}",
                           self.seed["users"][user]["access_token"], body, {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def tool(self, tool: str, body: dict) -> dict:
        status, got = http("POST", f"{self.seed['base']}/chat/agent/{tool}", self.token, body)
        if status != 200:
            raise Failed(f"the agent's {tool}: HTTP {status} {got}")
        return got

    def a2a(self, method: str, params: dict) -> dict:
        """One JSON-RPC call on the agent's A2A surface; its result, or Failed with the JSON-RPC error."""
        status, got = http("POST", f"{self.seed['base']}/chat/a2a", self.token,
                           {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": method, "params": params},
                           {"A2A-Version": "1.0"})
        if status != 200 or "result" not in got:
            raise Failed(f"the agent's A2A {method}: HTTP {status} {got}")
        return got["result"]

    def ask(self, title: str) -> str:
        """The agent asks the member for work in the channel; the request's id (``wr_…``)."""
        got = self.tool("send_work_request", {"to": self.me["handle"], "channel": self.conv, "title": title,
                                              "text": "Please bump the parser.", "idempotency_key": uuid.uuid4().hex})
        return got["request"]["id"].removeprefix("request:")

    def request(self, d: Daemon, request: str) -> dict:
        """The request as ``d``'s daemon shows it (its route reads the server's own)."""
        return d.api("GET", f"/chat/requests/{request}")

    def propose(self, area: str, body: dict) -> str:
        got = self.tool("propose", {"area": area, "body": body, "idempotency_key": uuid.uuid4().hex})
        return got["proposal"]["id"].removeprefix("request:")

    def card(self, d: Daemon, proposal: str) -> dict:
        """The proposal's card in the channel, once ``d``'s device has it."""
        def cached():
            page = d.api("GET", f"/chat/conversations/{self.conv}/messages")
            return next((m for m in page.get("messages") or [] if (m.get("rule") or {}).get("proposal") == proposal), None)

        return look(f"the proposal's card to reach {d.name}'s device", cached, step=SERVER_STEP)


def rq_setup(r: Rq) -> str:
    for d in (r.owner, r.member):
        wait_link_settled(d, "connect, subscribe and catch up")
    got = r.server("owner", "GET", "/settings")
    got = r.server("owner", "PUT", "/settings", {"outside_agents": True, "if_version": got["version"]})
    r.server("owner", "PUT", "/settings", {"agent_work_requests": True, "if_version": got["version"]})
    made = r.owner.api("POST", "/chat/agents", {"name": "planner-bot", "grants": {
        "channels": [r.conv], "chat": True, "work_requests": True, "library": "propose", "rules": "propose",
        "learnings": "none"}})
    r.token = made["token"]
    r.me = look("the member's handle", lambda: (lambda me: me if me.get("handle") else None)(r.member.api("GET", "/chat").get("me") or {}))
    return f"agent {made['agent']} may ask for work and propose to the Library and the rules in #{r.conv[:6]}…"


def rq_withdrawn(r: Rq) -> str:
    """UC-43: the agent's A2A CancelTask (server.md: the request action ``delete``) withdraws it; the member's
    daemon then shows it canceled, with nothing left to do and the withdrawal in its exchange."""
    request = r.ask("Bump the parser to 2.4")
    look("the member's daemon to offer the request", lambda: r.request(r.member, request).get("actions"), step=SERVER_STEP)
    task = r.a2a("CancelTask", {"id": f"request:{request}"})
    if (task.get("status") or {}).get("state") != "TASK_STATE_CANCELED":
        raise Failed(f"the agent's task is not canceled: {task.get('status')}")
    shown = r.request(r.member, request)
    if shown.get("state") != "canceled" or shown.get("actions"):
        raise Failed(f"the member's daemon does not show the request withdrawn with nothing to do: {shown}")
    if "deleted" not in [e.get("type") for e in shown.get("exchange") or []]:
        raise Failed(f"the withdrawal is not in the request's exchange: {shown.get('exchange')}")
    return f"request {request[:11]}… canceled by its sender; the member's daemon offers nothing on it"


def rq_question(r: Rq) -> str:
    """UC-44: the member's supervisor asks a clarifying question, the agent answers over A2A, and both are in
    the exchange the member's daemon shows. A supervisor asks through its request_status verb, which a run
    can't reach (the verbs answer only processes under a session); the verb queues the server's ``question``
    act with ``as: {session}``, and this step sends that same act as the member."""
    request = r.ask("Upgrade the tokenizer")
    look("the member's daemon to offer the request", lambda: r.request(r.member, request).get("actions"), step=SERVER_STEP)
    r.server("member", "POST", f"/requests/{request}/act",
             {"action": "question", "expect": "submitted", "text": "Which version: 2.4 or 3.0?", "as": {"session": "rq-lead"}})
    if not r.request(r.member, request).get("open_question"):
        raise Failed("the question is not open on the request")
    task = r.a2a("SendMessage", {"message": {"role": "ROLE_USER", "messageId": uuid.uuid4().hex,
                                             "taskId": f"request:{request}", "parts": [{"text": "2.4; 3.0 is next quarter"}]}})
    if not task.get("task"):
        raise Failed(f"the agent's answer gave no task: {task}")
    shown = r.request(r.member, request)
    talk = [(e.get("type"), e.get("text")) for e in shown.get("exchange") or [] if e.get("type") in ("question", "answer")]
    if talk != [("question", "Which version: 2.4 or 3.0?"), ("answer", "2.4; 3.0 is next quarter")] or shown.get("open_question"):
        raise Failed(f"the member's daemon does not show the question and its answer: {shown}")
    return "the supervisor's question and the agent's A2A answer are in the exchange; nothing is left open"


def rq_take(r: Rq) -> str:
    """UC-49: the owner asks the member to take a plan (Ask a teammate); the member accepts one through their
    daemon, which sends the answer and starts no session, and rejects another with a reason the owner reads."""
    def asked(title: str) -> str:
        """The request's id, once the member's daemon lists it (the ask is queued: 202)."""
        status, got = http("POST", f"http://{LOCAL}:{r.owner.port}/v1/chat/conversations/{r.conv}/ask-teammate", r.owner.token,
                           {"to": r.me["sub"], "doc": "doc_rq_tokenizer", "title": title, "client_id": uuid.uuid4().hex})
        if status != 202:
            raise Failed(f"the owner's ask: HTTP {status} {got}")

        def listed():
            rows = r.member.api("GET", "/chat/requests?role=assignee")["requests"]
            return next((x for x in rows if x.get("title") == title and (x.get("about") or {}).get("plan")), None)

        return look("the owner's request to reach the member's daemon", listed, step=SERVER_STEP)["request"]

    def act(request: str, body: dict) -> dict:
        status, got = http("POST", f"http://{LOCAL}:{r.member.port}/v1/chat/requests/{request}/act", r.member.token, body)
        if status not in (200, 202):
            raise Failed(f"the member's {body['action']}: HTTP {status} {got}")
        return got

    take = asked(f"Take the tokenizer plan {uuid.uuid4().hex[:6]}")
    accepted = act(take, {"action": "accept", "expect": "submitted"})
    if accepted.get("session"):
        raise Failed(f"accepting a take request started a session: {accepted}")
    state = look("the accept to reach the server", lambda: (lambda s: s if s == "working" else None)(
        r.server("owner", "GET", f"/requests/{take}")["request"].get("state")), step=SERVER_STEP)
    other = asked(f"Take the cache plan {uuid.uuid4().hex[:6]}")
    act(other, {"action": "reject", "expect": "submitted", "reason": "I'm on the parser this sprint"})
    seen = look("the owner's daemon to show the reason", lambda: (lambda q: q if q.get("state") == "rejected" else None)(
        r.request(r.owner, other)), step=SERVER_STEP)
    if "I'm on the parser this sprint" not in [e.get("text") for e in seen.get("exchange") or []]:
        raise Failed(f"the owner does not read the reason: {seen.get('exchange')}")
    return f"one accepted ({state}, no session started), one rejected with the reason the owner reads"


def rq_library_proposal(r: Rq) -> str:
    """UC-84: the agent proposes a backlog item; the member's board lists it with the agent's name, and the
    Library has nothing new until the member approves it, after which the item is in the Library as theirs."""
    title = f"Nightly fuzzing {uuid.uuid4().hex[:6]}"
    proposal = r.propose("library", {"what": "backlog_item", "title": title, "text": "Fuzz the parser nightly.",
                                     "channel": r.conv})
    r.card(r.member, proposal)
    board = r.member.api("GET", f"/chat/proposals?conv={r.conv}").get("proposals") or []
    mine = next((p for p in board if p.get("proposal") == proposal), None)
    if not mine or mine.get("proposed_by") != "planner-bot" or mine.get("title") != title:
        raise Failed(f"the member's board does not list the proposal with the agent's name: {board}")

    def in_library():
        return next((x for x in r.member.api("GET", "/analysis-docs").get("docs") or [] if x.get("title") == title), None)

    if in_library():
        raise Failed("the proposal is in the Library before anyone approved it")
    decided = r.member.api("POST", f"/chat/suggestions/{proposal}/decide", {"action": "add", "conv": r.conv})
    if decided.get("decided") != "accepted" or decided.get("library") != title:
        raise Failed(f"approving did not accept the proposal and queue the item: {decided}")
    doc = look("the approved item to reach the Library", in_library, step=SERVER_STEP)
    if any(p.get("proposal") == proposal for p in r.member.api("GET", f"/chat/proposals?conv={r.conv}").get("proposals") or []):
        raise Failed("the board still lists the approved proposal")
    return f"listed as proposed by planner-bot; in the Library only once approved ({doc.get('doc_id')})"


def rq_rule_proposal(r: Rq) -> str:
    """UC-85: the agent proposes an organization rule; its card is the rule suggestion, marked with the
    agent's name, and adding it from the member's daemon writes the team rule both machines read."""
    text = f"Pin every parser dependency ({uuid.uuid4().hex[:6]})."
    proposal = r.propose("rules", {"scope": "org", "text": text, "why": "the 2.4 upgrade broke the build"})
    card = r.card(r.member, proposal)
    rule = card.get("rule") or {}
    if card.get("kind") != "suggestion" or rule.get("proposed_by") != "planner-bot" or rule.get("text") != text:
        raise Failed(f"the card is not a rule suggestion marked with the agent's name: {card}")
    if any(x.get("text") == text for x in r.member.api("GET", "/chat/rules").get("rules") or []):
        raise Failed("the rule is a team rule before anyone added it")
    decided = r.member.api("POST", f"/chat/suggestions/{proposal}/decide", {"action": "add", "conv": r.conv})
    name = (decided.get("rule") or {}).get("name")
    if decided.get("decided") != "accepted" or not name:
        raise Failed(f"adding did not accept the proposal and write the rule: {decided}")
    look("the owner's daemon to list the team rule",
         lambda: next((x for x in r.owner.api("GET", "/chat/rules").get("rules") or [] if x.get("text") == text), None),
         step=SERVER_STEP)
    r.owner.api("DELETE", f"/chat/rules/{name}")
    return f"a suggestion card proposed by planner-bot; added as team rule {name}, read on the owner's machine"


def section_rq(run: Run) -> None:
    """J3 and J4, a3, l2 and r2's requests and proposals: an outside agent's request withdrawn by it (UC-43) and
    one with a clarifying question it answers (UC-44), over its A2A surface; a teammate's request to take a plan
    accepted with no session, or rejected with a reason (UC-49); the agent's Library proposal on the board until a
    person approves it (UC-84) and its proposed rule as the rule suggestion (UC-85). Through the daemons' own
    routes (routes_chat.py) and the server code."""
    r = Rq(run)
    if not run.check("rq", "an admin lets an outside agent ask for work and propose", lambda: rq_setup(r)):
        return
    run.check("rq", "the sender withdraws its request, and the card shows it withdrawn (UC-43)", lambda: rq_withdrawn(r))
    run.check("rq", "a supervisor's clarifying question and the sender's answer show in the exchange (UC-44)",
              lambda: rq_question(r))
    run.check("rq", "a request to take a plan is accepted, or rejected with a reason (UC-49)", lambda: rq_take(r))
    run.check("rq", "an outside agent's Library proposal is a Drafting card with its name until a person approves it (UC-84)",
              lambda: rq_library_proposal(r))
    run.check("rq", "an outside agent's proposed rule is the rule suggestion, marked with its name (UC-85)",
              lambda: rq_rule_proposal(r))


SECTIONS["rq"] = section_rq


def run_sections(cards: list[str], keep: bool = False) -> list[tuple[str, str, str]]:
    """Each card's section in a run of its own: its own server, store and daemons. The server limits each
    address's signed-in calls a minute (``bearer_ip``), and in a local run both daemons and this driver
    are one address, so the sections together would exceed it where separate devices never would."""
    results: list[tuple[str, str, str]] = []
    for card in cards:
        try:
            with Run(keep) as run:
                SECTIONS[card](run)
                results += run.results
        except Failed as e:
            results.append(("FAIL", f"{card}: setup", str(e)))
    return results


# -- z1: the use cases no journey step reaches, and the report ------------------------------------------

DESIGN = Path(os.environ.get("BRINDLE_TEAM_CHAT_DESIGN_DIR", ROOT.parent / "brindle-design" / "team-chat"))
SPEC = DESIGN / "spec.md"
REPORT = DESIGN / "e2e-report.md"
USE_CASE_IDS = tuple(
    f"UC-{number:02d}"
    for first, last in ((1, 6), (10, 55), (60, 71), (80, 92))
    for number in range(first, last + 1)
)
BROWSER = "app/e2e/chat.e2e.ts"
B_C2 = f"{BROWSER}::c2 a mention in a channel reaches the Inbox, opens the channel at the message and clears its mark"
B_S3 = (f"{BROWSER}::s3 Active work: Tell a teammate's session, check its status, and read its transcript with no "
        "answer buttons")
B_B2 = (f"{BROWSER}::b2 a channel linked to Slack carries the mark and its pop-up, and a message from Slack is tagged "
        "via Slack")
B_OFF = f"{BROWSER}::r2 with Team chat switched off for the organization, the Channels and Direct messages groups are gone"
CHAT = "app/src/screens/Chat"
ACTIVE = f"{CHAT}/ActiveWork.test.tsx::s3 "
MARKS = (f"{CHAT}/ChatMarks.test.tsx::c2 a mention raises the Inbox number, marks the channel and notifies; an "
         "ordinary message, a muted channel, a non-member mention and pause each behave as specified")
INBOX_KINDS = "app/src/screens/Inbox/InboxQueue.test.tsx::c2 each chat Inbox kind renders from its shape"
INBOX_A3 = ("app/src/screens/Inbox/InboxQueue.test.tsx::a3 a work request's row opens it with Accept and Reject, and "
            "Reject sends the reason")
TOLD = ("app/src/screens/Session/Native/Conversation.test.tsx::s3 a Told-by card stays in view when its turn folds and "
        "a teammate reading sees no answer buttons")
BOARD = ("app/src/screens/Library/libraryStages.test.ts::r2 a card moved within its column keeps its place after "
         "reload and a drop on another column is refused")
BOARD_LINKS = "app/src/screens/Library/libraryStages.test.ts::r2 the board and Active work link both ways"
ASK = f"{CHAT}/LibraryCard.test.tsx::l2 Ask a teammate queues a plan request and exposes a refusal in the channel"
TAKE = ("app/src/screens/Library/LibraryBoard.take.test.tsx::taking a card keeps it in Approved under the taker and "
        "Build moves it to Building")
SUGGESTION = "app/src/screens/Knowledge/KnowledgeScreen.test.tsx::r2 a suggestion card adds a team rule with a scope"
ROUTES = "tests/test_routes_chat.py::"
POSTED = f"{ROUTES}test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced"
NOTICE = ("tests/test_native_supervisor.py::test_s2_a_teammates_message_is_a_data_notice_that_unblocks_nothing_and_a_"
          "private_session_uploads_nothing")
WORK = "tests/test_work_requests.py::test_a3_accepting_starts_a_session_under_the_restricted_preset_and_rejecting_sends_the_reason"
PERMISSION = "tests/test_session_log.py::test_s2_permission_request_is_published_and_the_answer_path_is_reserved"
CHAT_LIBRARY = ("tests/test_chat_library.py::test_l2_a_member_without_access_gets_title_and_kind_only_and_a_supervisors_"
                "attachment_waits_for_its_owner_or_the_policy")

# Tests outside the journey that cover a use case (section 7's tests and the cards' own), run with it and
# reported beside its steps. A use case in neither this table nor a journey step's name is a gap.
ELSEWHERE: dict[str, list[str]] = {
    "UC-02": ["tests/test_chat_link.py::test_f3_offline_device_resumes_from_its_last_sequence_once_in_order"],
    "UC-03": ["tests/test_plan_outbox.py::test_f3_a_chat_send_goes_through_the_plan_outbox"],
    "UC-04": ["tests/test_chat_link.py::test_f3_a_removed_member_fetches_nothing_and_the_cache_is_deleted"],
    "UC-06": ["tests/test_chat_link.py::test_f3_a_session_type_conversation_is_cached_with_no_schema_change"],
    "UC-13": [f"{CHAT}/Chat.test.tsx::c1 a reply opens in the thread panel", POSTED],
    "UC-14": [INBOX_KINDS],
    "UC-15": [POSTED],
    "UC-16": [ACTIVE + "Active work lists a teammate's session", B_S3],
    "UC-17": [BOARD_LINKS],
    "UC-18": [ACTIVE + "Tell and Check status work from a row", B_S3],
    "UC-19": [ACTIVE + "Tell and Check status work from a row", NOTICE, B_S3],
    "UC-20": [ACTIVE + "the picker finds a teammate's session by its goal, and picking it mentions the session"],
    "UC-21": [ACTIVE + "the picker finds a teammate's session by its goal, and picking it mentions the session"],
    "UC-22": [MARKS],
    "UC-23": [INBOX_KINDS],
    "UC-24": [PERMISSION, B_S3],
    "UC-25": [TOLD, B_S3],
    "UC-26": [INBOX_KINDS, "tests/test_inbox_team.py::test_c2_chat_rows_come_through_the_existing_inbox_feed"],
    "UC-27": ["tests/test_inbox_team.py::test_c2_chat_rows_come_through_the_existing_inbox_feed"],
    "UC-28": [INBOX_KINDS],
    "UC-29": [B_C2],
    "UC-30": [ACTIVE + "a tag rename leaves earlier messages unchanged"],
    "UC-31": [INBOX_A3],
    "UC-32": [TOLD, B_S3],
    "UC-33": [MARKS],
    "UC-34": ["app/src/screens/Settings/Organization.test.tsx::r2 the chat switches save"],
    "UC-36": [f"{CHAT}/LibraryCard.test.tsx::l2 a member without access sees the title and kind, no Open, and asks "
              "for access", CHAT_LIBRARY],
    "UC-37": ["tests/test_redact.py::test_l2_a_text_attachment_is_masked_before_upload"],
    "UC-39": ["tests/test_mcp_server.py::test_s2_each_of_the_seven_verbs_is_in_the_mcp_server_and_the_native_tool_list"],
    "UC-40": [NOTICE],
    "UC-41": [WORK, "tests/test_permissions.py::test_a3_the_restricted_preset_decides_as_its_table_says"],
    "UC-42": [WORK, INBOX_A3],
    "UC-45": ["tests/test_knowledge.py::test_l2_a_recorded_decision_is_queued_for_the_library"],
    "UC-46": [BOARD],
    "UC-47": [BOARD],
    "UC-48": [ASK],
    "UC-50": [TAKE],
    "UC-51": [BOARD_LINKS],
    "UC-52": [BOARD, ASK, TAKE],
    "UC-53": [WORK],
    "UC-54": [SUGGESTION],
    "UC-55": ["tests/test_learned_rules.py::test_r2_a_rule_change_pushes_the_index",
              "tests/test_learned_rules.py::test_r2_team_rules_enter_only_through_load_rule_packs"],
    "UC-60": [MARKS, B_C2],
    "UC-61": [MARKS, f"{ROUTES}test_c2_a_read_marker_and_mute_show_at_once_and_leave_through_the_outbox_while_a_"
              "taken_handle_waits"],
    "UC-62": ["app/src/screens/Inbox/notify.test.ts::c2 pause holds a notification and raises it when the pause ends"],
    "UC-63": [f"{CHAT}/Slack.test.tsx::b2 linking a channel marks its header and a message from Slack shows under the "
              "person's name tagged via Slack", f"{CHAT}/Slack.test.tsx::b2 unlinking a channel clears its mark", B_B2],
    "UC-64": ["app/src/screens/Settings/Integrations.test.tsx::b2 the Slack card connects and disconnects"],
    "UC-65": [TOLD, "app/src/screens/Session/Native/turns.test.ts::s3 a told card is not folded with its turn"],
    "UC-66": ["tests/test_session_log.py::test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame"],
    "UC-69": [NOTICE],
    "UC-71": [ACTIVE + "the chip shows the tag and the goal"],
    "UC-80": [MARKS, "app/src/screens/Inbox/notify.test.ts::c2 pause holds a notification and raises it when the "
              "pause ends"],
    "UC-82": [CHAT_LIBRARY],
    "UC-86": [ACTIVE + "Active work lists a teammate's session", B_S3],
    "UC-88": [SUGGESTION],
    "UC-90": [PERMISSION],
    "UC-92": [f"{ROUTES}test_z1_with_team_chat_off_no_chat_route_or_verb_is_reachable", B_OFF],
}

# What this run found that the report states beside the tables (spec section 1: every difference, and why).
NOTES = [
    "**Server.** Apart from what c1 found (below), no difference from the spec was found in the server's answers. One property of a local run: "
    "the server allows each address 120 signed-in calls a minute (`bearer_ip`), and here both daemons and the "
    "driver are one address, so the sections run together got HTTP 429 in a3 and b2. Separate devices never share "
    "an address, so this is not a spec difference; each section now runs against a server of its own.",
    "**brindle, fixed in z1.** With Team chat off, the session routes (`/chat/sessions/{root}/private`, `/tag`, "
    "`/tell`) read the path and the body before checking that chat was on, and `private` and `tag` then worked "
    "locally. UC-92 says the daemon's chat routes refuse: each now answers 403 `chat_off` first "
    "(`tests/test_routes_chat.py::test_z1_with_team_chat_off_no_chat_route_or_verb_is_reachable`).",
    "**Screens the spec records as differing from the mock-up.** UC-45 and UC-88: Team rules is an entry in the "
    "Library's rail beside Decisions, where the mock-up draws tabs. UC-87: the Library opens from the button at "
    "the foot of the sidebar, where the app keeps it; the mock-up draws a row near the top. UC-48: Ask a teammate "
    "sends the message only; the plan's owner does not change in this build. UC-50: taking a plan is the "
    "plan-ownership work already in the app, so it is reported through that work's test. UC-89: the settings rail "
    "and an inline status line stand where the mock-up draws tabs and toasts. No other built screen was found to "
    "differ.",
    "**Not reached by any test** (the gaps table below): these use cases have no journey step and no test of "
    "their own. Their screens and routes are built, but nothing in this run exercises them.",
]

# c1's screens (and the Inbox filter, UC-83), in the app's own tests beside section c1's steps.
SCREENS = f"{CHAT}/Chat.test.tsx::"
SUGGESTED = [SCREENS + "c1 the suggested channel is created only when accepted, and links the project",
             SCREENS + "c1 Not now on the suggested channel creates nothing and is remembered on this machine"]
CREATE = SCREENS + "c1 the create control makes a channel with its name, visibility and members, and Members adds a person to it"
ELSEWHERE.update({
    "UC-10": [SCREENS + "c1 a channel opened from the sidebar shows the root address and its linked repositories in its header"],
    "UC-11": [CREATE],
    "UC-12": [CREATE],
    "UC-35": [SCREENS + "c1 a direct conversation becomes a group conversation when a third person is added from Members"],
    "UC-38": [SCREENS + "l2 the composer links a Library document and resolves mentions before sentence punctuation"],
    "UC-70": SUGGESTED,
    "UC-83": ["app/src/screens/Inbox/InboxQueue.test.tsx::c2 the Inbox remembers the filter last chosen, per person on "
              "this device"],
})
NOTES.insert(-1,
    "**c1, found and built.** UC-35: a direct conversation's people are fixed on the server (adding to one answers "
    "422), so adding a third person from Members now starts the group conversation of all of them and opens it; the "
    "app used to call the members route the server refuses. UC-83: the Inbox filter was one setting for the device; "
    "it is now kept per person on the device (D-13, D-95). UC-70: the sidebar suggested a channel per local "
    "checkout; it now suggests one per root Git address, from `GET /v1/chat/repos` (D-93). A daemon cached a "
    "conversation it created only when the server's member event arrived, so its creator's first send was refused "
    "for a moment (`not_a_member`); it now caches the create reply (D-92). With that, UC-35's step found that a "
    "message posted between another member's bootstrap and their new subscription reached their device only with "
    "the next message; the link now reads a newly joined conversation once its subscription is confirmed (D-94). "
    "**Server difference, fixed.** UC-12: the server added a team to a channel, but its people route listed "
    "people and sessions only, and no route listed teams to a chat member (`/orgs/{org}/teams` needs the "
    "budgets permission), so the app's Members picker could not offer a team. The server's people route now "
    "lists the organization's teams (pawdelta-web `team-chat/fix-chat-teams-list`), the daemon passes them on "
    "with their size, and the journey's member finds the team in their own picker (D-96).")

# rq's screens and the daemon's half of its decisions, beside section rq's steps.
REQUEST_CARD = f"{CHAT}/WorkRequest.test.tsx::"
WORK_REQUESTS = "tests/test_work_requests.py::"
PROPOSED = WORK_REQUESTS + "test_r2_an_outside_agents_proposal_changes_nothing_until_a_person_accepts_it"
ELSEWHERE.update({
    "UC-44": [REQUEST_CARD + "UC-44 the supervisor's question and the sender's answer show in the exchange list, the "
              "agent's words as data"],
    "UC-49": [REQUEST_CARD + "UC-49 a teammate's request to take a plan is accepted with no checkout, or rejected with a "
              "reason in the shared form",
              WORK_REQUESTS + "test_l2_accepting_a_teammates_request_to_take_a_plan_sends_the_answer_and_starts_nothing"],
    "UC-84": ["app/src/screens/Library/LibraryVersions.test.tsx::UC-84 an outside agent's proposal is a Drafting card "
              "with its name, and changes nothing until a person approves it", PROPOSED],
    "UC-85": ["app/src/screens/Knowledge/KnowledgeScreen.test.tsx::UC-85 an outside agent's proposed learning is the "
              "suggestion card, marked with its name, accepted as proposed", PROPOSED],
})
ELSEWHERE["UC-54"] = ELSEWHERE["UC-54"] + [WORK_REQUESTS + "test_r2_a_suggestion_added_for_one_repository_is_written_in_its_checkout"]
NOTES.insert(-1,
    "**rq, found and built.** UC-84 and UC-85: an outside agent's proposal card (a `suggestion` message carrying "
    "`rule.proposal`) showed in a channel as plain text, the daemon could not decide it, and the Library board "
    "never listed one. The daemon now decides a proposal through the suggestion route (a learning or a repository "
    "rule is written in this machine's checkout, refused before the server decides when there is none; a Library "
    "item is created as the person's own), `GET /v1/chat/proposals` lists the open Library proposals, the board "
    "shows them in Drafting marked with the agent's name, and a proposed rule or learning is the rule suggestion "
    "with the agent's name and its own scope. UC-49: accepting a request to take a plan tried to start a session "
    "and asked for a checkout; it now sends the answer only, and Reject on any request uses the shared reason form "
    "(spec section 2). UC-54: adding a suggestion with the repository scope answered 400 (its reply was changed "
    "after it was made); fixed. **Server, as built.** The member's request list (`GET .../chat/requests`) lists "
    "work requests only, so a board reads proposals from the cards in its channels; and a supervisor's question "
    "needs the session the request concerns (`as`), which only the request_status verb sends, so UC-44's step "
    "sends that same act as the member.")

# Active work's empty line (UC-67, beside s3's journey step), the Library from the sidebar's foot (UC-87) and the
# house style of Team chat's screens (UC-89), in the app's own tests.
ELSEWHERE.update({
    "UC-67": [ACTIVE + "a channel whose repository has no sessions shows Active work's empty line"],
    "UC-87": [SCREENS + "c1 the Library opens from the Library button at the foot of the sidebar"],
    "UC-89": [SCREENS + "c1 channel messages keep the house style: Prose's type scale, ages in minutes, a growing "
              "text area, confirms in place, an inline status line and the settings rail"],
})

PERSONAS = {"david": "owner", "maya": "member", "jon": "teammate"}     # the mock-up's names, as the run's roles


def use_cases() -> list[tuple[str, str]]:
    """Section 1's use cases, ``(id, title)``, with the mock-up's people named by their role in the run."""
    import re

    found = []
    for line in SPEC.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\| (UC-\d+) \| (.+?) \| ", line)
        if not m:
            continue
        title = re.sub(r"\b(david|maya|jon)\b", lambda w: PERSONAS[w.group(1).lower()].capitalize()
                       if w.group(1)[0].isupper() else PERSONAS[w.group(1)], m.group(2), flags=re.I)
        title = title.replace("**", "").replace("|", "/")
        found.append((m.group(1), title if len(title) <= 160 else title[:157].rsplit(" ", 1)[0] + "…"))
    return found


def _kind(entry: str) -> str:
    path = entry.split("::", 1)[0]
    return "pytest" if path.endswith(".py") else ("playwright" if path.endswith(".e2e.ts") else "vitest")


def _child_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEAM_CHAT_CHECK"))}


def run_elsewhere(entries: list[str]) -> dict[str, tuple[str, str]]:
    """Run each test of ELSEWHERE once: the pytest tests in one child pytest, the vitest files in one
    ``vitest run``, the browser journey in one ``playwright test``; each entry's outcome from the reports."""
    import re

    wanted = sorted(set(entries))
    got: dict[str, tuple[str, str]] = {e: ("FAIL", "no result: the test did not run") for e in wanted}
    nodes = [e for e in wanted if _kind(e) == "pytest"]
    if nodes:
        out = subprocess.run([sys.executable, "-m", "pytest", *nodes, "-q", "-p", "no:cacheprovider", "-rA"],
                             cwd=str(ROOT), env=_child_env(), capture_output=True, text=True, check=False).stdout
        seen: dict[str, list[str]] = {}
        for outcome, node in re.findall(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+)", out, re.M):
            seen.setdefault(node.split("[", 1)[0], []).append(outcome)
        for node in nodes:
            outcomes = seen.get(node, [])
            if outcomes:
                got[node] = ("PASS", "pytest") if set(outcomes) == {"PASSED"} else ("FAIL", ", ".join(outcomes))
    app = ROOT / "app"
    with tempfile.TemporaryDirectory(prefix="team-chat-z1-") as tmp:
        tests = [e for e in wanted if _kind(e) == "vitest"]
        if tests:
            files = sorted({e.split("::", 1)[0].removeprefix("app/") for e in tests})
            report_file = Path(tmp) / "vitest.json"
            npx = shutil.which("npx") or "npx"
            subprocess.run([npx, "vitest", "run", *files, "--reporter=json", f"--outputFile={report_file}"],
                           cwd=str(app), env=_child_env(), capture_output=True, text=True, check=False)
            try:
                results = json.loads(report_file.read_text()).get("testResults", [])
            except (OSError, ValueError):
                results = []
            for entry in tests:
                file, title = entry.split("::", 1)
                hits = [a.get("status") for t in results if str(t.get("name", "")).endswith(file.removeprefix("app/"))
                        for a in t.get("assertionResults", []) if a.get("title") == title]
                if hits:
                    got[entry] = ("PASS", "vitest") if set(hits) == {"passed"} else ("FAIL", ", ".join(hits))
        journeys = [e for e in wanted if _kind(e) == "playwright"]
        if journeys:
            report_file = Path(tmp) / "playwright.json"
            npx = shutil.which("npx") or "npx"
            subprocess.run([npx, "playwright", "test", BROWSER.removeprefix("app/"), "--reporter=json"], cwd=str(app),
                           env={**_child_env(), "PLAYWRIGHT_JSON_OUTPUT_NAME": str(report_file)},
                           capture_output=True, text=True, check=False)
            try:
                suites = json.loads(report_file.read_text()).get("suites", [])
            except (OSError, ValueError):
                suites = []
            specs: dict[str, list[str]] = {}

            def walk(suite: dict) -> None:
                for spec in suite.get("specs", []):
                    specs.setdefault(spec.get("title", ""), []).extend(
                        f"{t.get('projectName')} {t.get('status')}" for t in spec.get("tests", []))
                for inner in suite.get("suites", []):
                    walk(inner)

            for suite in suites:
                walk(suite)
            for entry in journeys:
                runs = specs.get(entry.split("::", 1)[1], [])
                if runs:
                    ok = all(r.endswith(" expected") for r in runs)
                    got[entry] = ("PASS" if ok else "FAIL", "browser: " + ", ".join(sorted(runs)))
    return got


def _commit(repo: Path) -> str:
    got = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(repo), capture_output=True, text=True,
                         check=False)
    return got.stdout.strip() or "unknown"


def covering(journey: list[tuple[str, str]], elsewhere: dict[str, tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    """Each use case and the steps that cover it, ``(step, result)``: the journey steps (``(outcome, name)``)
    whose name gives its id, then its tests in ELSEWHERE with their result in ``elsewhere``. The report's
    table is built from this, and so is the final gate's coverage check (``uncovered``)."""
    import re

    steps: dict[str, list[tuple[str, str]]] = {}
    for outcome, name in journey:
        for uc in re.findall(r"UC-\d+", name):
            steps.setdefault(uc, []).append((f"journey: {name.split(' (UC-')[0]}", outcome))
    for uc, entries in ELSEWHERE.items():
        for entry in entries:
            steps.setdefault(uc, []).append((f"{'browser' if _kind(entry) == 'playwright' else 'test'}: `{entry}`",
                                             elsewhere.get(entry, ("FAIL", ""))[0]))
    return steps


def journey_steps() -> list[str]:
    """Every journey step's name, read from this file's ``run.check`` calls without running them. A name
    that is not a literal is left out, so its use cases count as uncovered rather than covered."""
    import ast

    return [call.args[1].value for call in ast.walk(ast.parse(Path(__file__).read_text()))
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "check"
            and isinstance(call.func.value, ast.Name) and call.func.value.id == "run" and len(call.args) > 1
            and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str)]


def uncovered() -> list[str]:
    """The use cases of section 1 with no journey step and no test: the report's "Not covered by any step",
    known without a run. ``scripts/team_chat_check.py --final`` fails on each."""
    steps = covering([("", name) for name in journey_steps()], {})
    return [uc for uc in USE_CASE_IDS if uc not in steps]


def write_report(results: list[tuple[str, str, str]], elsewhere: dict[str, tuple[str, str]]) -> list[str]:
    """docs/design/team-chat/e2e-report.md: each use case of section 1, the steps that cover it and their
    results from this run, then every journey step. Returns the use cases no step covers."""
    import datetime

    steps = covering([(outcome, name) for outcome, name, _ in results], elsewhere)
    rows, gaps = [], []
    for uc, title in use_cases():
        covered = steps.get(uc, [])
        if not covered:
            gaps.append(uc)
            rows.append(f"| {uc} | {title} | none | not covered |")
            continue
        verdict = "PASS" if all(o == "PASS" for _, o in covered) else "FAIL"
        rows.append(f"| {uc} | {title} | {'<br>'.join(f'{s} ({o})' for s, o in covered)} | {verdict} |")
    passed = sum(1 for o, _, _ in results if o == "PASS") + sum(1 for o, _ in elsewhere.values() if o == "PASS")
    total = len(results) + len(elsewhere)
    lines = [
        "# Team chat: the final run (card z1)",
        "",
        "Every use case of `spec.md` section 1, the steps that cover it, and their results from one run. "
        "Written by `scripts/team_chat_e2e.py --all --write-report`, which runs what z1's one test runs "
        "(`scripts/team_chat_e2e.py::test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip`): "
        "the journey runs two brindle daemons from this checkout against the server repository's code, run "
        "locally with its in-memory store, one server per section; the tests outside the journey run beside it, "
        f"the browser journey (`{BROWSER}`) in WebKit and Chromium over the fake daemon.",
        "",
        f"- Run on {datetime.date.today().isoformat()}; brindle at `{_commit(ROOT)}` (with this branch's changes), "
        f"the server at `{_commit(server_repo())}`.",
        f"- {passed} of {total} steps passed: {len(results)} journey steps and {len(elsewhere)} tests outside it.",
        f"- {len(rows) - len(gaps)} of {len(rows)} use cases are covered by at least one step; {len(gaps)} are not "
        "(listed at the end).",
        "- Reproduce: `BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_e2e.py --all "
        "--write-report`.",
        "",
        "## What the run found",
        "",
        *[f"- {note}" for note in NOTES],
        "",
        "## Use cases",
        "",
        "| UC | Use case | Steps that cover it (result) | Result |",
        "|---|---|---|---|",
        *rows,
        "",
        "## Journey steps",
        "",
        "| Result | Step | Detail |",
        "|---|---|---|",
        *[f"| {o} | {n} | {d.replace('|', '/')} |" for o, n, d in results],
        "",
        "## Not covered by any step",
        "",
        ", ".join(gaps) if gaps else "None.",
        "",
    ]
    REPORT.write_text("\n".join(lines))
    return gaps


def run_all(keep: bool = False, write: bool = False) -> list[tuple[str, str, str]]:
    """Every section, then the tests outside the journey; with ``write``, the report too (only on request:
    a check such as z1's test changes no tracked file). Returns every step's result."""
    results = run_sections(list(SECTIONS), keep)
    elsewhere = run_elsewhere([e for entries in ELSEWHERE.values() for e in entries])
    if write:
        write_report(results, elsewhere)
    return results + [(o, f"outside the journey: {e}", d) for e, (o, d) in sorted(elsewhere.items())]


def report(results: list[tuple[str, str, str]]) -> int:
    for outcome, name, detail in results:
        print(f"{outcome} {name}" + (f": {detail}" if detail else ""))
    failed = [r for r in results if r[0] != "PASS"]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed or not results else 0


def test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip():
    """z1's one test (spec section 7): every section against the real server code, no skip."""
    repo = server_repo()
    assert (repo / "scripts" / "brindle_local_backend.py").exists(), \
        f"the server repository is not at {repo}: set BRINDLE_SERVER_REPO"
    results = run_all()
    failed = [r for r in results if r[0] != "PASS"]
    assert results and not failed, failed


def remote_main(args: argparse.Namespace) -> int:
    """``--server``: the sections against a deployed server, then what such a run leaves out."""
    import team_chat_remote

    global REMOTE
    cards = args.card or list(SECTIONS)
    outside = [] if args.card else [entry for entries in ELSEWHERE.values() for entry in entries]
    if args.dry_run:
        print("\n".join(team_chat_remote.plan(args.server, cards, outside)))
        return 0
    REMOTE = args.server
    code = report(run_sections(team_chat_remote.runnable(cards), args.keep))
    for line in team_chat_remote.not_run(cards, outside):
        print(line)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--card", choices=sorted(SECTIONS), action="append", help="run this card's section")
    which.add_argument("--all", action="store_true", help="every section: z1's one test")
    which.add_argument("--sign-in", nargs=2, metavar=("SEED", "USER"), help=argparse.SUPPRESS)
    parser.add_argument("--keep", action="store_true", help="keep the run's folder and logs")
    parser.add_argument("--write-report", action="store_true",
                        help="with --all: write e2e-report.md in the Team Chat design directory")
    parser.add_argument("--server", metavar="URL", help="run against this deployed server (team_chat_remote.py); "
                        "every section unless --card names some")
    parser.add_argument("--dry-run", action="store_true", help="with --server: print the plan and call nothing")
    args = parser.parse_args(argv)
    if args.server and (args.sign_in or args.write_report):
        parser.error("--server goes with --card or --all only (the report describes a local run)")
    if args.dry_run and not args.server:
        parser.error("--dry-run goes with --server")
    if not (args.server or args.card or args.all or args.sign_in):
        parser.error("one of the arguments --card --all --server is required")
    if args.write_report and not args.all:
        parser.error("--write-report goes with --all")
    if args.write_report and not SPEC.is_file():
        parser.error(f"spec.md is missing at {SPEC}; set BRINDLE_TEAM_CHAT_DESIGN_DIR")
    if args.server:
        return remote_main(args)
    if args.sign_in:
        sign_in_main(*args.sign_in)
        return 0
    return report(run_all(args.keep, args.write_report) if args.all else run_sections(args.card, args.keep))


if __name__ == "__main__":
    raise SystemExit(main())
