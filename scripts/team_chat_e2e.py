#!/usr/bin/env python3
"""Team chat end to end on one machine: brindle daemons against the real server code, run locally.

The journey driver of docs/design/team-chat/spec.md (sections 1, 3 and 7). Each run starts the
server repository's local backend (``scripts/brindle_local_backend.py``: the real API, an in-memory
store, a local signing key) and two brindle daemons from this checkout, each with its own
BRINDLE_HOME, all in a fresh folder with ports of their own, so separate runs never share a store,
a server or a port. Nothing reaches AWS, and ~/.brindle and the desktop app are never touched.

    uv run python scripts/team_chat_e2e.py --card f3     # one card's section
    uv run python scripts/team_chat_e2e.py --all         # every section: z1's one test

The server repository comes from BRINDLE_SERVER_REPO, by default the path in SERVER_REPO below;
its Python from BRINDLE_SERVER_PYTHON, by default the nearest ``.venv`` at or above it.

Section f3, the thin slice (Phase 0): the owner's daemon sends a message through the server; the
member's daemon gets it once, as a thin event on the local delivery socket and then a fetch by
sequence into its device cache. Sending it again with the same idempotency key adds nothing.

Each daemon pins the run's signing key in its own process, in memory, as scripts/live_two_daemons.py
does. Until f3 wires the chat link into the daemon, the launcher here starts it beside the live docs
manager and adds two routes for this driver (``/v1/team-chat-slice/...``), in the daemon's process only.

z1's one test is ``test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip`` below:
``python -m pytest scripts/team_chat_e2e.py::test_z1_...`` runs it by its node id. It fails, never
skips, when the server repository is missing or a section is not built.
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
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from brindle.chat_stub import NotBuilt  # noqa: E402

SERVER_REPO = Path("/Users/davidlerner/Github/pawdelta-web/.brindle/worktrees/brindle/session-4")
LOCAL = "127.0.0.1"
PATIENCE = 60.0         # seconds a step waits for what it expects
STEP = 0.2              # between looks
USERS = ("owner", "member")


class Failed(AssertionError):
    pass


def look(what: str, check: Callable[[], object], within: float = PATIENCE):
    """``check()`` until it returns something true, or ``Failed`` after ``within`` seconds."""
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
        pace.wait(STEP)


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((LOCAL, port)) == 0


def http(method: str, url: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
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


class Server:
    def __init__(self, repo: Path, work: Path) -> None:
        self.repo, self.work = repo, work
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
        self.proc = subprocess.Popen([str(server_python(self.repo)), str(script), "--port", str(self.port),
                                      "--out", str(self.seed_path)],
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
        env.update({"BRINDLE_HOME": str(self.home), "BRINDLE_PRO_BASE_URL": self.server.seed["base"],
                    "BRINDLE_PRO_CREDENTIAL_STORE": "file", "BRINDLE_PRO_DEV": "1",
                    "BRINDLE_CACHE_DIR": str(self.home / "cache"), "PYTHONPATH": str(ROOT / "src")})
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
                    "messages": [{"seq": r["seq"], "id": r["id"], "text": (r["message"] or {}).get("text")}
                                 for r in rows]}
        finally:
            db.conn.close()

    state = await asyncio.to_thread(read)
    return JSONResponse({**state, "stats": dict(link.stats) if link else {},
                         "subscribed": sorted(link.subscribed) if link else [],
                         "live": bool(link and link.live), "off": link.off if link else None,
                         "calls": link.calls if link else 0, "in_calls": _in_server_calls()})


def daemon_main(argv: list[str]) -> None:
    """``brindle daemon`` with this run's key pinned and the slice's two routes; the chat link is the
    daemon's own (``start_chat_link`` in daemon/lifecycle.py)."""
    from starlette.routing import Route

    from brindle.daemon import app as daemon_app

    seed = json.loads(Path(argv[0]).read_text())
    pin(seed)
    SLICE.update(org=seed["chat"]["org"], conv=seed["chat"]["conv"])
    daemon_app.ROUTES.extend([
        Route("/v1/team-chat-slice/send", _slice_send, methods=["POST"]),
        Route("/v1/team-chat-slice/state", _slice_state, methods=["GET"]),
    ])
    from brindle.cli import app

    app(argv[1:], prog_name="brindle")


# -- the sections ----------------------------------------------------------------------------------


class Run:
    """One isolated run: its own folder, server, store, daemons and ports."""

    def __init__(self, keep: bool = False) -> None:
        self.keep = keep
        self.work = Path(tempfile.mkdtemp(prefix="team-chat-e2e-"))
        self.server = Server(server_repo(), self.work)
        self.daemons: dict[str, Daemon] = {}
        self.results: list[tuple[str, str, str]] = []

    def __enter__(self) -> Run:
        self.server.start()
        self.server.ready()
        for name in USERS:
            self.daemons[name] = Daemon(name, self.server, self.work)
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
        except (Failed, NotBuilt) as e:
            self.results.append(("FAIL", f"{card}: {name}", str(e)))
            return False
        self.results.append(("PASS", f"{card}: {name}", detail or ""))
        return True


def section_f3(run: Run) -> None:
    """J1 foundation: a message from one device reaches a second once, as a thin event plus a fetch."""
    owner, member = run.daemons["owner"], run.daemons["member"]

    def state(d: Daemon) -> dict:
        return d.api("GET", "/team-chat-slice/state")

    def settled(d: Daemon):
        """Live, subscribed, caught up to the head, and no server call in flight."""
        s = state(d)
        row = s["row"] or {}
        quiet = not s["calls"] and not s["in_calls"]
        return s if s["live"] and s["subscribed"] and row.get("have", -1) >= row.get("head", 0) and quiet else None

    def wait_settled(d: Daemon, what: str) -> dict:
        try:
            return look(f"{d.name}'s chat link to {what}", lambda: settled(d))
        except Failed as e:
            s = state(d)
            raise Failed(f"{e}; its link: live={s['live']} off={s['off']} subscribed={s['subscribed']} "
                         f"row={s['row']} calls={s['calls']} in_calls={s['in_calls']}") from None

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
        return f"seq {sent['seq']} cached once on the member's device after 1 thin event and 1 fetch"

    if not run.check("f3", "a sent message reaches the second device once", arrives):
        return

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

    if not run.check("f3", "a repeated send is applied once", once):
        return

    def threads_return() -> str:
        for d in (owner, member):
            s = wait_settled(d, "return from every server call")
            if s["in_calls"]:
                raise Failed(f"{d.name}'s threads are still inside chat server calls: {s['in_calls']}")
        return "no daemon thread is left inside a chat server call once the links settle"

    run.check("f3", "the daemons' worker threads return (real transport)", threads_return)


def section_c2(run: Run) -> None:
    raise NotBuilt("c2", "team_chat_e2e.section_c2")


def section_s3(run: Run) -> None:
    raise NotBuilt("s3", "team_chat_e2e.section_s3")


def section_l2(run: Run) -> None:
    raise NotBuilt("l2", "team_chat_e2e.section_l2")


def section_r2(run: Run) -> None:
    raise NotBuilt("r2", "team_chat_e2e.section_r2")


def section_a3(run: Run) -> None:
    raise NotBuilt("a3", "team_chat_e2e.section_a3")


def section_b2(run: Run) -> None:
    raise NotBuilt("b2", "team_chat_e2e.section_b2")


SECTIONS: dict[str, Callable[[Run], None]] = {
    "f3": section_f3, "c2": section_c2, "s3": section_s3, "l2": section_l2, "r2": section_r2,
    "a3": section_a3, "b2": section_b2,
}


def write_report(results: list[tuple[str, str, str]]) -> None:
    """docs/design/team-chat/e2e-report.md: every use case of section 1 and its outcome."""
    raise NotBuilt("z1", "team_chat_e2e.write_report")


def run_sections(cards: list[str], keep: bool = False) -> list[tuple[str, str, str]]:
    with Run(keep) as run:
        for card in cards:
            try:
                SECTIONS[card](run)
            except NotBuilt as e:
                run.results.append(("FAIL", card, str(e)))
        return run.results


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
    results = run_sections(list(SECTIONS))
    write_report(results)
    assert all(outcome == "PASS" for outcome, _, _ in results), results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--card", choices=sorted(SECTIONS), action="append", help="run this card's section")
    which.add_argument("--all", action="store_true", help="every section: z1's one test")
    which.add_argument("--sign-in", nargs=2, metavar=("SEED", "USER"), help=argparse.SUPPRESS)
    parser.add_argument("--keep", action="store_true", help="keep the run's folder and logs")
    args = parser.parse_args(argv)
    if args.sign_in:
        sign_in_main(*args.sign_in)
        return 0
    try:
        results = run_sections(list(SECTIONS) if args.all else args.card, args.keep)
    except Failed as e:
        print(f"FAIL setup: {e}")
        return 1
    return report(results)


if __name__ == "__main__":
    raise SystemExit(main())
