"""The processes of one run: DynamoDB Local, the local Library, and N brindle installations.

Everything a run makes lives under its run directory, which ``Run.close``
removes. The person's own ~/.brindle, its database, its tmux server and its
running sessions are never touched: each installation has its own
BRINDLE_HOME, its own private tmux server (``tmux -L``), file-based
credentials, a daemon on its own Unix socket ($BRINDLE_HOME/daemon.sock)
and TCP port, and its own checkout.

What is shared with the person's machine, and why (see README):

* Claude Code's sign-in. Workers need a signed-in Claude, and its Keychain
  entry belongs to a config folder, so the installations use brindle's own
  Claude config home (``~/Library/Application Support/brindle/config/claude``)
  unless PLAN_E2E_CLAUDE_CONFIG_HOME names another signed-in one. Claude Code
  writes transcripts under its ``projects/`` folder and remembers each folder
  it ran in in ``.claude.json``; ``Run.close`` removes both for the run's paths.
* git's global identity (~/.gitconfig): commits in the test repo use it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from common import (BRINDLE_ROOT, HERE, LOCAL, Blocked, Failed, cache_dir, clean_env, free_port, http, listening,
                    until)

STARTUP = 120.0           # seconds a process gets to come up
SOCKET_PATH_MAX = 103     # bytes in a Unix socket path on macOS (sun_path is 104, with its NUL)
OWNER = "owner.pid"       # in the run dir: the pid of the run.py that made it


def dashed(path: Path | str) -> str:
    """Claude Code's folder name for ``path`` under its projects/ (every character but a letter or
    digit a dash, as brindle.claude_scratch.dashed_name; a path past 200 characters gets a hash
    after its first 200, so the run dir's own name is still a prefix of its folders')."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def owner_alive(run_dir: Path) -> bool:
    """Whether the harness process that made ``run_dir`` is still running (its pid, still a Python
    running this harness, so a reused pid doesn't count)."""
    try:
        pid = int((run_dir / OWNER).read_text().strip())
    except (OSError, ValueError):
        return False
    got = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return got.returncode == 0 and "plan_ownership_e2e" in got.stdout

# A daemon trusts only entitlement keys pinned in brindle/pro/keys.py: each test
# daemon pins this run's local Library key in its own process, in memory only
# (as scripts/live_two_daemons.py does). Its agents' brindle processes (the MCP
# server, hooks, the CLI) are processes of their own: PIN_SITE pins the key in them.
PINNED_DAEMON = (
    "import sys\n"
    "from brindle.pro import keys\n"
    "keys.PINNED_KEYS[sys.argv[1]] = sys.argv[2]\n"
    "from brindle.cli import app\n"
    "app(sys.argv[3:], prog_name='brindle')\n")

# sitecustomize.py in a folder first on an installation's PYTHONPATH, which its daemon passes on to every
# agent: each Python process it starts trusts this run's local Library key too. Without it an agent's MCP
# server verifies no entitlement: read_analysis_doc says it isn't signed in, and every tool that checks
# the entitlement fetches another (which fails the same way) on each call, so assign takes minutes.
PIN_SITE = (
    "# The plan-ownership e2e harness's: this run's local Library key, trusted in every brindle process.\n"
    "try:\n"
    "    from brindle.pro import keys as _keys\n"
    "except ImportError:\n"
    "    pass\n"
    "else:\n"
    "    _keys.PINNED_KEYS[{kid!r}] = {key!r}\n")

# Run in an installation's home (its env), for what has no daemon route: a sign-in stored as
# `brindle account login` stores one (auth.py: save, mark the sign-in replaced, clear the entitlement
# cache), so a "not logged in" its daemon cached on disk after an earlier sign-in ended is forgotten.
HELPER = (
    "import json, sys\n"
    "from brindle.pro import auth, license\n"
    "from brindle.pro.credentials import FileStore\n"
    "FileStore().save(json.loads(sys.stdin.read()))\n"
    "auth._note_signin()\n"
    "license.clear_cache()\n")

# The person's checkout registered with brindle (in its env), as opening brindle in the repository does.
ADOPT = (
    "import sys\n"
    "from brindle import workspaces\n"
    "from brindle.db import DB\n"
    "workspaces.adopt_root(DB(), sys.argv[1])\n")


def _stop_group(proc: subprocess.Popen | None, grace: float = 30.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(grace)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(grace)
    except ProcessLookupError:
        pass


# -- DynamoDB Local -------------------------------------------------------------------------------


class DynamoLocal:
    """AWS's DynamoDB Local (setup_dynamodb_local.py fetched it), on a SQLite file in the run dir."""

    def __init__(self, run: Path) -> None:
        from setup_dynamodb_local import find_java

        manifest = cache_dir() / "dynamodb-local.json"
        if not manifest.exists():
            raise Blocked(f"DynamoDB Local isn't set up: run `uv run python {HERE}/setup_dynamodb_local.py` "
                          f"(it downloads AWS's DynamoDB Local into {cache_dir()})")
        self.folder = Path(json.loads(manifest.read_text())["dynamodb_local"])
        if not (self.folder / "DynamoDBLocal.jar").exists():
            raise Blocked(f"{manifest} names a folder that is gone: run setup_dynamodb_local.py again")
        self.java = find_java()          # the system's Java, found each run
        self.data = run / "dynamodb"
        self.log = run / "logs" / "dynamodb-local.log"
        self.port = free_port()
        self.proc: subprocess.Popen | None = None

    @property
    def endpoint(self) -> str:
        return f"http://{LOCAL}:{self.port}"

    def start(self) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [str(self.java), f"-Djava.library.path={self.folder / 'DynamoDBLocal_lib'}", "-jar",
             str(self.folder / "DynamoDBLocal.jar"), "-sharedDb", "-disableTelemetry", "-dbPath", str(self.data), "-port", str(self.port)],
            cwd=str(self.folder), stdout=open(self.log, "w"), stderr=subprocess.STDOUT, start_new_session=True)

        def up():
            if self.proc.poll() is not None:
                raise Blocked(f"DynamoDB Local exited ({self.proc.returncode}); see {self.log}")
            return listening(self.port)
        until("DynamoDB Local to listen", up, STARTUP)

    def stop(self) -> None:
        _stop_group(self.proc)
        self.proc = None


# -- the run's mail server (Mailpit) --------------------------------------------------------------


MAILPIT_IMAGE = "axllent/mailpit"
# Where Docker Desktop and Homebrew put the docker program, which is often not on an agent's PATH.
DOCKER_FOLDERS = (Path.home() / ".docker" / "bin", Path("/Applications/Docker.app/Contents/Resources/bin"),
                  Path("/usr/local/bin"), Path("/opt/homebrew/bin"))


def find_docker() -> Path | None:
    """The docker program: on PATH, else in one of the usual install folders."""
    found = shutil.which("docker")
    if found:
        return Path(found)
    return next((folder / "docker" for folder in DOCKER_FOLDERS if os.access(folder / "docker", os.X_OK)), None)


class Mailpit:
    """A local fake mail server for this run alone: Mailpit, on two free loopback ports (SMTP and its
    HTTP API and web page), its messages in the run dir. The ``mailpit`` program when it is on PATH,
    else ``docker run axllent/mailpit`` with both ports published on loopback, else Blocked. Every
    Library of the run sends to it (``BRINDLE_SMTP_HOST``/``BRINDLE_SMTP_PORT``: plain SMTP, no login),
    and the cases read what it received from ``GET /api/v1/messages``."""

    def __init__(self, run: Path, tag: str) -> None:
        self.dir = run / "mailpit"
        self.log = run / "logs" / "mailpit.log"
        self.smtp_port = free_port()
        self.http_port = free_port()
        self.container = f"pe2e-mailpit-{tag}"      # a run's own name: parallel runs never share one
        self.kind = ""                               # "mailpit" or "docker", once started
        self.docker: Path | None = None
        self.env: dict = {}
        self.proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://{LOCAL}:{self.http_port}"

    def start(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        flags = ["--max", "0", "--disable-version-check", "--smtp-disable-rdns"]   # keep every message; no network
        exe = shutil.which("mailpit")
        env = clean_env()
        if exe:
            self.kind = "mailpit"
            cmd = [exe, "--smtp", f"{LOCAL}:{self.smtp_port}", "--listen", f"{LOCAL}:{self.http_port}",
                   "--database", str(self.dir / "mailpit.db"), *flags]
        else:
            self.docker = find_docker()
            if self.docker is None:
                raise Blocked("no local mail server: install Mailpit (`brew install mailpit`, or see "
                              "https://mailpit.axllent.org/docs/install/) or Docker, whose `docker run "
                              f"{MAILPIT_IMAGE}` the harness falls back to")
            self.kind = "docker"
            # Its own folder first on PATH: Docker Desktop's credential helper lives beside it.
            env["PATH"] = os.pathsep.join([str(self.docker.parent), env.get("PATH", "")])
            cmd = [str(self.docker), "run", "--rm", "--name", self.container,
                   "-p", f"{LOCAL}:{self.smtp_port}:1025", "-p", f"{LOCAL}:{self.http_port}:8025",
                   MAILPIT_IMAGE, *flags]
        self.env = env
        self.proc = subprocess.Popen(cmd, cwd=str(self.dir), env=env, stdout=open(self.log, "w"),
                                     stderr=subprocess.STDOUT, start_new_session=True)

        def up():
            if self.proc.poll() is not None:
                raise Blocked(f"Mailpit ({self.kind}) exited ({self.proc.returncode}); see {self.log}")
            if not (listening(self.smtp_port) and listening(self.http_port)):
                return None
            status, got = http("GET", f"{self.url}/api/v1/info", within=5.0)
            return status == 200 and isinstance(got, dict)
        # docker may pull the image first
        until("Mailpit to listen", up, STARTUP + (180.0 if self.kind == "docker" else 0.0))

    def messages(self) -> list[dict]:
        """Every message it has received, newest first (the API's summaries: ID, To, Subject, ...)."""
        out: list[dict] = []
        while True:
            status, got = http("GET", f"{self.url}/api/v1/messages?start={len(out)}&limit=500")
            if status != 200 or not isinstance(got, dict):
                raise Failed(f"Mailpit's message list: HTTP {status} {str(got)[:300]}")
            page = got.get("messages") or []
            out += page
            if not page or len(out) >= int(got.get("messages_count") or got.get("total") or 0):
                return out

    def stop(self) -> None:
        _stop_group(self.proc)
        self.proc = None
        if self.kind == "docker" and self.docker is not None:
            subprocess.run([str(self.docker), "rm", "-f", self.container], env=self.env, capture_output=True)

    def container_running(self) -> bool:
        if self.kind != "docker" or self.docker is None:
            return False
        got = subprocess.run([str(self.docker), "ps", "-q", "--filter", f"name=^{self.container}$"],
                             env=self.env, capture_output=True, text=True)
        return bool(got.stdout.strip())


def recipients(message: dict) -> list[str]:
    """The addresses a Mailpit message summary was sent to (To, Cc and Bcc), lower-cased."""
    return [(a.get("Address") or "").lower() for key in ("To", "Cc", "Bcc") for a in message.get(key) or []]


# -- the local Library (pawdelta-web) -------------------------------------------------------------


@dataclass
class Person:
    name: str
    role: str                     # the team org role: owner, admin or member
    access: str                   # on the test plan: author, edit, comment or admin
    email: str = ""


class WebServer:
    """The local Library. ``name`` tells two apart in one run (their folder, log and tables);
    ``ownership="off"`` starts one as a server from before plan ownership."""

    def __init__(self, run: Path, web: Path, people: list[Person], dynamo: DynamoLocal | None,
                 name: str = "library", ownership: str = "on", mailpit: Mailpit | None = None) -> None:
        self.run, self.web, self.people, self.dynamo = run, web, people, dynamo
        self.name, self.ownership = name, ownership
        self.mailpit = mailpit            # the run's mail server; None: Workspace SMTP with the person's credentials
        self.out = run / name
        self.log = run / "logs" / f"{name}.log"
        self.port = free_port()           # the public port: the front door, which the issuer names
        self.inner = free_port()          # where the Library itself listens, behind the door
        self.door: FaultProxy | None = None
        self.proc: subprocess.Popen | None = None
        self.seed: dict = {}

    def _store_args(self) -> list[str]:
        prefix = "pe2e" if self.name == "library" else f"pe2e-{self.name}"
        return (["--dynamo-endpoint", self.dynamo.endpoint, "--prefix", prefix] if self.dynamo else ["--snapshot"])

    def _launcher(self) -> list[str]:
        return ["uv", "run", "--no-project", "--python", "3.13", "--with-requirements", str(self._requirements()),
                "python", str(HERE / "web_server.py"), "--web", str(self.web), "--out", str(self.out)]

    def check_consistency(self) -> dict:
        """pawdelta-web's own consistency checker (scripts/check_plan_ownership.py) over this Library's
        store, as it stands: ``{checked, problems}``."""
        people = json.dumps([{"name": p.name, "email": p.email, "role": p.role} for p in self.people])
        got = subprocess.run(self._launcher() + ["--port", "0", "--people", people, "--check-consistency"]
                             + self._store_args(), cwd=str(self.run), env=clean_env(), capture_output=True, text=True)
        if got.returncode != 0 or not got.stdout.strip():
            raise Failed(f"the consistency checker didn't run: {got.stderr.strip()[-800:]}")
        return json.loads(got.stdout.strip().splitlines()[-1])

    def _requirements(self) -> Path:
        """pawdelta-web's runtime requirements less python3-saml (it needs the xmlsec C
        libraries, and only SAML SSO imports it, lazily)."""
        lines = [line for line in (self.web / "requirements.txt").read_text().splitlines()
                 if not line.strip().startswith("python3-saml")]
        path = self.run / f"{self.name}-requirements.txt"
        path.write_text("\n".join(lines) + "\n")
        return path

    def start(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        people = json.dumps([{"name": p.name, "email": p.email, "role": p.role} for p in self.people])
        if self.door is None:
            self.door = FaultProxy(self.inner, self.port, log=self.run / "logs" / f"{self.name}-requests.log")
        cmd = self._launcher() + ["--port", str(self.port), "--listen-port", str(self.inner), "--people", people,
                                  "--ownership", self.ownership]
        cmd += self._store_args()
        env = clean_env()                       # no BRINDLE_* from the shell: no SMTP credentials unless passed below
        if self.mailpit is not None:
            # The run's Mailpit: plain SMTP to loopback, no login (pawdelta-web mail.py's test-only path).
            env.update(BRINDLE_SMTP_HOST=LOCAL, BRINDLE_SMTP_PORT=str(self.mailpit.smtp_port))
        else:
            for k in ("BRINDLE_SMTP_PASSWORD", "BRINDLE_SMTP_USER", "BRINDLE_SMTP_LOGIN"):
                if os.environ.get(k):
                    env[k] = os.environ[k]      # real email (run.py --real-smtp): Workspace SMTP credentials
        self.proc = subprocess.Popen(cmd, cwd=str(self.run), env=env, stdout=open(self.log, "w"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        seed = self.out / "seed.json"

        def up():
            if self.proc.poll() is not None:
                raise Blocked(f"the local Library exited ({self.proc.returncode}); see {self.log}")
            return seed.exists() and listening(self.inner)
        until("the local Library to start and seed its accounts", up, STARTUP + 180)
        self.seed = json.loads(seed.read_text())

    def stop(self) -> None:
        _stop_group(self.proc)
        self.proc = None
        if self.door is not None:
            self.door.stop()
            self.door = None

    @property
    def base(self) -> str:
        return self.seed["base_url"]

    def account(self, name: str) -> dict:
        return self.seed["accounts"][name]

    def api(self, method: str, path: str, who: str, body: dict | None = None) -> tuple[int, dict | list]:
        """``who``'s call to the server on the driver's own sign-in (the seed's ``web`` family), refreshed
        once its 15-minute access token has expired, as the web app refreshes its session."""
        from brindle.pro.auth import CLIENT_ID   # the client id the server accepts, as brindle sends it

        web = self.account(who)["web"]
        status, got = http(method, self.base + path, web["access_token"], body)
        if status != 401:
            return status, got
        code, fresh = http("POST", self.base + "/token/refresh", None, {
            "grant_type": "refresh_token", "refresh_token": web["refresh_token"], "client_id": CLIENT_ID})
        if code != 200 or not isinstance(fresh, dict) or "access_token" not in fresh:
            raise Failed(f"refreshing {who}'s sign-in to the server: {code} {fresh}")
        web.update(access_token=fresh["access_token"], refresh_token=fresh["refresh_token"])
        return http(method, self.base + path, web["access_token"], body)

    def sign_in_again(self, name: str) -> dict:
        """A fresh sign-in for ``name`` from the running Library (web_server.py answers it), as the person
        signs in again once an admin's deactivation ended every sign-in of theirs for the team. The seed's
        account takes the new driver and spare families; the ``daemon`` family returned is for their
        installation (``Installation.sign_in_again``)."""
        acct = self.account(name)
        tag = uuid.uuid4().hex[:8]
        req, answer = self.out / f"sign-in-{tag}.json", self.out / f"signed-in-{tag}.json"
        part = req.with_suffix(".part")
        part.write_text(json.dumps({"sub": acct["sub"]}))
        part.replace(req)
        until(f"the Library to sign {name} in again", answer.exists, 60.0)
        got = json.loads(answer.read_text())
        answer.unlink()
        if "error" in got:
            raise Failed(f"signing {name} in again: {got['error']}")
        acct.update(web=got["web"], spare=got["spare"], **got["daemon"])
        return got["daemon"]

    def mail(self) -> list[dict]:
        path = Path(self.seed.get("mail_log") or self.out / "mail.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# -- the wire between an installation and its Library ---------------------------------------------


def token_family(token: str) -> str | None:
    """The token family (``fid``) an access token names, read without verifying it: only to tell at
    the front door whose request it is."""
    import base64

    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("fid")
    except (IndexError, ValueError, AttributeError):
        return None


def machine_address(family: str | None) -> str:
    """The client address the front door names for a request (X-Forwarded-For): one of its own in 10/8 for
    each token family, so each installation (and the driver's own sign-in) counts as a machine of its own
    against the Library's per-IP limits, as it would on the internet; the loopback address for a request
    that carries no access token (a refresh, a sign-in)."""
    import hashlib

    if not family:
        return LOCAL
    a, b, c = hashlib.sha256(family.encode()).digest()[:3]
    return f"10.{a}.{b}.{c}"


Seen = list[tuple[str, str, "int | None"]]     # (method, path, the Library's status, or None if never sent)


def split_headers(pairs) -> list[str]:
    """The names of the headers in ``pairs`` ((name, value) each) whose name or value holds a CR or
    LF: copied on, such a header would end the header block early and add lines of its own (HTTP
    response or request splitting), so the door refuses the message instead."""
    return [repr(k) for k, v in pairs if any(c in str(k) + str(v) for c in "\r\n")]


class FaultProxy:
    """The local Library's front door: a pass-through HTTP proxy in the driver's process, on the
    Library's public port (the one its tokens and entitlements name as their issuer, so every caller
    must use it), forwarding to the port the Library really listens on. Every caller goes through it:
    the installations, the driver, a WebSocket upgrade (tunnelled byte for byte) and a reply of unknown
    length (passed on as it comes). A request goes on unchanged but for its ``X-Forwarded-For``, which
    the proxy sets to the address of the machine it came from (:func:`machine_address`), as a front door
    names its client: whatever the caller sent there is dropped.

    A case arms a rule for one installation's requests, told apart by the token family of the bearer
    token they carry (:class:`WireScope`), for the next request that matches it:

    * ``drop_reply``: the request reaches the server and is handled there, and the connection is
      then closed with no reply, so brindle never learns the answer (a reply lost on the way back);
    * ``refuse``: the connection is closed before the request is sent on, so the server never sees it.

    Nothing of brindle's or the server's is changed: this is the network between them."""

    def __init__(self, upstream_port: int, port: int = 0, log: Path | None = None) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.upstream = upstream_port
        self.log = open(log, "a", buffering=1) if log else None    # one line per request, for a failed run
        self.rules: dict[str, list] = {}       # family -> [method, path regex, action, requests left or None]
        self.fired: dict[str, Seen] = {}       # family -> the requests a rule met
        self.seen: dict[str | None, Seen] = {} # family -> every request it sent, armed or not
        self.lock = threading.Lock()
        self.log_lock = threading.Lock()       # the request log's lines, written from every handler thread
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def _forward(self) -> None:
                import http.client

                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                if bad := split_headers(self.headers.items()):
                    self._refuse(None, f"the caller's headers {', '.join(bad)} hold a CR or LF")
                    return
                if (self.headers.get("Upgrade") or "").lower() == "websocket":
                    proxy._tunnel(self, body)
                    return
                auth = self.headers.get("Authorization") or ""
                family = token_family(auth[7:]) if auth[:7].lower() == "bearer " else None
                action = proxy._take(family, self.command, self.path)
                if action == "refuse":
                    proxy._note(family, (self.command, self.path, None), fired=True)
                    self._close_upstream()
                    self.close_connection = True
                    return
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("connection", "keep-alive", "proxy-connection", "x-forwarded-for")}
                headers["X-Forwarded-For"] = machine_address(family)
                try:
                    resp = self._send(body, headers)
                except (OSError, http.client.HTTPException):
                    self._close_upstream()
                    self.send_error(502, "the local Library is not answering")
                    self.close_connection = True
                    return
                proxy._note(family, (self.command, self.path, resp.status), fired=action == "drop_reply")
                try:
                    if action != "drop_reply" and (bad := split_headers(resp.getheaders())):
                        resp.read()
                        self._close_upstream()
                        self._refuse(family, f"the Library's reply headers {', '.join(bad)} hold a CR or LF")
                        return
                    if action == "drop_reply":
                        resp.read()
                        self._close_upstream()
                        self.close_connection = True
                        return
                    self._reply(resp)
                    if resp.will_close:                # the Library closes it: so does the door
                        self._close_upstream()
                        self.close_connection = True
                except (OSError, http.client.HTTPException):
                    self._close_upstream()             # the caller went away mid-reply
                    self.close_connection = True

            def _send(self, body: bytes | None, headers: dict):
                """The request on this caller's own connection to the Library, one for each connection to the
                door, so requests on one connection reach the Library one after another as they would without
                it. A kept-alive connection the Library has meanwhile closed while idle is replaced once: the
                request never reached it."""
                import http.client

                reused = getattr(self, "upstream", None) is not None
                if not reused:
                    self.upstream = http.client.HTTPConnection(LOCAL, proxy.upstream)
                try:
                    self.upstream.request(self.command, self.path, body=body, headers=headers)
                    return self.upstream.getresponse()
                except (ConnectionError, http.client.BadStatusLine):
                    if not reused:
                        raise
                self._close_upstream()
                self.upstream = http.client.HTTPConnection(LOCAL, proxy.upstream)
                self.upstream.request(self.command, self.path, body=body, headers=headers)
                return self.upstream.getresponse()

            def _refuse(self, family: str | None, why: str) -> None:
                """A message the door won't copy on (``split_headers``): the caller gets 502 and the
                request log says why."""
                proxy._log(f"{family or '-'} {self.command} {self.path} -> 502 refused by the door: {why}")
                self.send_error(502, "a header held a line break")
                self.close_connection = True

            def _close_upstream(self) -> None:
                if getattr(self, "upstream", None) is not None:
                    self.upstream.close()
                    self.upstream = None

            def finish(self) -> None:
                self._close_upstream()
                super().finish()

            def _reply(self, resp) -> None:
                self.send_response_only(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                        # A reply header is written without any line break it carried.
                        self.send_header(k.replace("\r", "").replace("\n", ""), v.replace("\r", "").replace("\n", ""))
                if resp.getheader("Content-Length") is not None or self.command == "HEAD" \
                        or resp.status in (204, 304):
                    data = resp.read()
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)
                    return
                self.send_header("Transfer-Encoding", "chunked")    # a stream: pass each piece on as it comes
                self.end_headers()
                while chunk := resp.read1(65536):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward

        self.server = ThreadingHTTPServer((LOCAL, port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _tunnel(self, handler, body: bytes | None) -> None:
        """A WebSocket upgrade: the request is sent on as it came, then bytes flow both ways untouched
        until either side closes."""
        import socket
        import threading

        try:
            up = socket.create_connection((LOCAL, self.upstream))
        except OSError:
            handler.send_error(502, "the local Library is not answering")
            return
        head = handler.requestline + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in handler.headers.items()) + "\r\n"
        handler.close_connection = True

        def pump(read, write) -> None:
            try:
                while data := read(65536):
                    write(data)
            except OSError:
                pass
            finally:
                for s in (up, handler.connection):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        try:
            up.sendall(head.encode("latin-1") + (body or b""))
        except OSError:
            up.close()
            return
        back = threading.Thread(target=pump, args=(up.recv, handler.wfile.write), daemon=True)
        back.start()
        pump(handler.rfile.read1, up.sendall)     # read1: whatever the request's reader had buffered first
        back.join()
        up.close()

    def _note(self, family: str | None, entry: tuple, *, fired: bool) -> None:
        with self.lock:
            self.seen.setdefault(family, []).append(entry)
            if fired and family:
                self.fired.setdefault(family, []).append(entry)
            method, path, status = entry
            self._log(f"{family or '-'} {method} {path} -> "
                      f"{status if status is not None else 'not sent'}{' (fault)' if fired else ''}")

    def _log(self, line: str) -> None:
        """One line in the request log, if there is one, stamped with the time."""
        with self.log_lock:
            if self.log:
                self.log.write(f"{time.strftime('%H:%M:%S')} {line}\n")

    def _take(self, family: str | None, method: str, path: str) -> str | None:
        with self.lock:
            rule = self.rules.get(family) if family else None
            if rule and rule[0] == method and rule[1].search(path):
                if rule[3] is not None:
                    rule[3] -= 1
                    if rule[3] <= 0:
                        del self.rules[family]
                return rule[2]
        return None

    def scope(self, family: str | None) -> "WireScope":
        if not family:
            raise Failed("a sign-in whose access token names no token family: its requests can't be told apart")
        return WireScope(self, family)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        with self.log_lock:
            if self.log:
                self.log.close()
                self.log = None


class WireScope:
    """One installation's requests at its Library's front door (those carrying its sign-in's token family)."""

    def __init__(self, door: FaultProxy, family: str) -> None:
        self.door, self.family = door, family

    def arm(self, method: str, path_regex: str, action: str, count: int | None = 1) -> None:
        """Its next ``count`` matching requests (None: every one until ``disarm``) get ``action``."""
        if action not in ("drop_reply", "refuse"):
            raise ValueError(action)
        with self.door.lock:
            self.door.rules[self.family] = [method, re.compile(path_regex), action, count]
            self.door.fired.setdefault(self.family, []).clear()

    def disarm(self) -> None:
        with self.door.lock:
            self.door.rules.pop(self.family, None)

    @property
    def fired(self) -> Seen:
        with self.door.lock:
            return self.door.fired.setdefault(self.family, [])

    @property
    def seen(self) -> Seen:
        with self.door.lock:
            return self.door.seen.setdefault(self.family, [])


# -- the throwaway test repository ----------------------------------------------------------------


TEST_FILES = {
    "README.md": "# plan-ownership e2e test repo\n\nThrowaway: made and removed by scripts/plan_ownership_e2e.\n",
    "notes/one.txt": "one: todo\n",
    "notes/two.txt": "two: todo\n",
    ".brindle/config.json": json.dumps({
        # Claude only (no Codex here): the dev workers and the pipeline's reviewer.
        "default_agent": "dev.claude-haiku",
        "review_profile": "review.claude-sonnet.low",
        "reviewer": "review.claude-sonnet.low",
        # One cheap check: with none, the supervisor is told to propose some (add_checks), which asks the person.
        "checks": ["git diff --check HEAD"],
        "goal_audit": False,
        # The session builds on main, the repo's default branch: without this the pipeline approves each
        # branch and then hands the merge to the supervisor instead of merging it (pipeline.py).
        "auto_merge_default_branch": True,
    }, indent=2) + "\n",
}


class TestRepo:
    """A bare 'origin' and one clone per person, all in the run dir."""

    def __init__(self, run: Path) -> None:
        self.origin = run / "origin.git"
        self.seed = run / "seed-repo"

    def _git(self, *args: str, cwd: Path) -> str:
        got = subprocess.run(["git", *args], cwd=str(cwd), env=clean_env(), capture_output=True, text=True)
        if got.returncode != 0:
            raise Failed(f"git {' '.join(args)} in {cwd}: {got.stderr.strip()}")
        return got.stdout.strip()

    def create(self) -> None:
        self.seed.mkdir(parents=True)
        self._git("init", "-q", "-b", "main", cwd=self.seed)
        for rel, text in TEST_FILES.items():
            path = self.seed / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self._git("add", "-A", cwd=self.seed)
        self._git("commit", "-q", "-m", "test repo", cwd=self.seed)
        self._git("clone", "-q", "--bare", str(self.seed), str(self.origin), cwd=self.seed.parent)
        shutil.rmtree(self.seed)

    def clone(self, into: Path) -> Path:
        into.parent.mkdir(parents=True, exist_ok=True)
        self._git("clone", "-q", str(self.origin), str(into), cwd=into.parent)
        return into

    def mains(self, checkouts: list[Path]) -> dict[Path, str]:
        """Where ``main`` points in origin and in each of ``checkouts`` that exists (``Context.begin``)."""
        return {p: self._git("rev-parse", "main", cwd=p) for p in [self.origin, *checkouts] if p.exists()}

    def put_back(self, mains: dict[Path, str]) -> None:
        """``main`` back where :meth:`mains` found it, in origin and each checkout, so what one case
        merged or pushed (a session works on its checkout's ``main``) is never a later case's start: a
        worker whose note already reads done has nothing to commit. A checkout on ``main`` is reset to
        it (its worktree too); one on another branch only has the ref moved. Its ``origin/main`` follows."""
        for path, sha in mains.items():
            if path == self.origin:
                self._git("update-ref", "refs/heads/main", sha, cwd=path)
                continue
            if self._git("rev-parse", "--abbrev-ref", "HEAD", cwd=path) == "main":
                self._git("reset", "-q", "--hard", sha, cwd=path)
            else:
                self._git("update-ref", "refs/heads/main", sha, cwd=path)
            if self.origin in mains:
                self._git("update-ref", "refs/remotes/origin/main", mains[self.origin], cwd=path)

    def origin_file(self, rel: str, ref: str = "main") -> str:
        got = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=str(self.origin), env=clean_env(),
                             capture_output=True, text=True)
        return got.stdout if got.returncode == 0 else ""


# -- one brindle installation ---------------------------------------------------------------------


def brindle_python() -> str:
    """An interpreter with this checkout's brindle and its dependencies."""
    try:
        import brindle  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    got = subprocess.run(["uv", "run", "--project", str(BRINDLE_ROOT), "python", "-c",
                          "import sys, brindle; print(sys.executable)"],
                         cwd=str(BRINDLE_ROOT), env=clean_env(), capture_output=True, text=True)
    if got.returncode != 0:
        raise Blocked(f"no interpreter with brindle: {got.stderr.strip()[-500:]}")
    return got.stdout.strip().splitlines()[-1]


def checkout_path(path: str) -> str:
    """PATH less every folder holding another ``brindle`` (the installed app's engine, ~/.local/bin).

    A daemon whose interpreter lives in a worktree writes an installed brindle found on PATH
    into its agents' hooks and MCP server (providers.engine_invocation), so the test's agents
    would run the installed app's code instead of this checkout's. With none on PATH it names
    its own interpreter, ``python -P -m brindle``: this checkout."""
    keep = []
    for folder in path.split(os.pathsep):
        exe = Path(folder) / "brindle" if folder else None
        if exe and exe.exists() and BRINDLE_ROOT.resolve() not in exe.resolve().parents:
            continue
        keep.append(folder)
    return os.pathsep.join(keep)


def claude_home() -> Path:
    """The signed-in Claude config home the installations' workers use (see the module doc)."""
    override = os.environ.get("PLAN_E2E_CLAUDE_CONFIG_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "brindle" / "config" / "claude"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "brindle" / "config" / "claude"


def require_claude_home() -> Path:
    """claude_home(), once it is signed in. brindle runs Claude Code with a home of its own only after
    a status check there said signed in (provider_homes.SIGNED_IN); without that the installations'
    agents would run in ~/.claude, and the clean-up would look for their records in the wrong place."""
    from brindle import provider_homes

    home = claude_home()
    if not (home / provider_homes.SIGNED_IN).exists():
        raise Blocked(f"{home} isn't a signed-in Claude config home (no {provider_homes.SIGNED_IN} there): sign "
                      "in to Claude inside the brindle app once, or set PLAN_E2E_CLAUDE_CONFIG_HOME to one that is")
    return home


@dataclass
class Installation:
    person: Person
    root: Path                    # <run>/people/<name>
    server: WebServer
    python: str
    tag: str                      # unique per run, for the tmux server name
    proc: subprocess.Popen | None = None
    port: int = 0
    token: str = ""
    checkout: Path | None = None
    starts: int = 0
    log_dir: Path = field(default_factory=Path)
    wire: "WireScope | None" = None       # this brindle's requests at its Library's front door (made in prepare)
    source: Path | None = None            # another brindle checkout's src to run instead of this one's

    @property
    def base_url(self) -> str:
        return self.server.base

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def pin_dir(self) -> Path:
        """Where its ``sitecustomize.py`` (PIN_SITE) is: first on its PYTHONPATH."""
        return self.root / "pin"

    @property
    def tmux_socket(self) -> str:
        return f"pe2e-{self.tag}-{self.root.name}"     # root: people/<name>, or extra/<key> for an extra one

    def env(self) -> dict:
        env = clean_env()
        env.update({
            "BRINDLE_HOME": str(self.home),
            "BRINDLE_NO_ACTIVE_PING": "1",
            "BRINDLE_TMUX_SOCKET": self.tmux_socket,
            "BRINDLE_CACHE_DIR": str(self.root / "cache"),
            "BRINDLE_PRO_BASE_URL": self.base_url,
            "BRINDLE_PRO_CREDENTIAL_STORE": "file",
            "BRINDLE_PRO_DEV": "1",
            "BRINDLE_VISUALS": "1",
            "BRINDLE_CLAUDE_CONFIG_HOME": str(claude_home()),
            "BRINDLE_AGY_BIN": "/nonexistent/agy",      # it would use the person's own sign-in
            "PYTHONPATH": os.pathsep.join([str(self.pin_dir), str(self.source or BRINDLE_ROOT / "src")]),
            "PATH": checkout_path(env.get("PATH", "")),
        })
        return env

    def prepare(self, repo: TestRepo) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        (self.root / "cache").mkdir(parents=True, exist_ok=True)
        self.pin_dir.mkdir(parents=True, exist_ok=True)
        seed = self.server.seed
        (self.pin_dir / "sitecustomize.py").write_text(PIN_SITE.format(kid=seed["kid"], key=seed["public_key_hex"]))
        acct = self.server.account(self.person.name)
        if self.source is not None:            # a second machine of this person's: its own sign-in
            acct = {**acct, **acct["spare"]}
        self._sign_in(acct)
        self.checkout = repo.clone(self.root / "checkout")
        # brindle opened in the clone, as a teammate who cloned the repository has: a Build looks for the
        # plan's repository among the checkouts brindle knows (plan_ownership._checkout), else not_cloned.
        got = subprocess.run([self.python, "-c", ADOPT, str(self.checkout)], env=self.env(), cwd=str(self.home),
                             capture_output=True, text=True)
        if got.returncode != 0:
            raise Failed(f"{self.person.name}: registering the checkout with brindle failed: {got.stderr[-1000:]}")

    def _sign_in(self, acct: dict) -> None:
        """Store ``acct``'s sign-in in this installation's credentials, as signing in to brindle does."""
        # Its sign-in's token family is what tells its requests apart at the front door (a refresh keeps it).
        self.wire = self.server.door.scope(token_family(acct["access_token"]))
        creds = {"access_token": acct["access_token"], "refresh_token": acct["refresh_token"],
                 "entitlement": acct["entitlement"], "base_url": self.base_url, "org_id": self.server.seed["org_id"]}
        got = subprocess.run([self.python, "-c", HELPER], input=json.dumps(creds), env=self.env(),
                             cwd=str(self.home), capture_output=True, text=True)
        if got.returncode != 0:
            raise Failed(f"{self.person.name}: storing credentials failed: {got.stderr[-1000:]}")

    def sign_in_again(self) -> None:
        """The person signs in to brindle again on this machine (after an admin's deactivation signed
        them out of the team): a fresh sign-in from the Library, stored as ``prepare`` stores the first."""
        fresh = self.server.sign_in_again(self.person.name)
        self._sign_in({**self.server.account(self.person.name), **fresh})

    def start(self) -> None:
        info = self.home / "daemon.json"
        if info.exists():
            info.unlink()
        self.starts += 1
        log = open(self.log_dir / f"daemon-{self.root.name}-{self.starts}.log", "w")   # root: the person, or an extra's key
        seed = self.server.seed
        # Its own Unix socket ($BRINDLE_HOME/daemon.sock, which every Python client on macOS and Linux
        # uses: hooks, the MCP server, the CLI; without it each waits out its timeout and works without
        # the daemon) and TCP (the port and token in daemon.json, as the app connects).
        sock = self.home / "daemon.sock"
        if len(str(sock).encode()) > SOCKET_PATH_MAX:
            raise Blocked(f"{sock} is longer than a Unix socket path may be ({SOCKET_PATH_MAX} bytes): "
                          "pass a shorter --run-dir")
        self.proc = subprocess.Popen(
            [self.python, "-c", PINNED_DAEMON, seed["kid"], seed["public_key_hex"], "daemon", "--tcp"],
            env=self.env(), stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=str(self.home))

        def up():
            if self.proc.poll() is not None:
                raise Blocked(f"{self.person.name}'s daemon exited ({self.proc.returncode}); see {log.name}")
            if not info.exists():
                return None
            got = json.loads(info.read_text())
            return got if got.get("port") and got.get("pid") == self.proc.pid and listening(got["port"]) else None

        got = until(f"{self.person.name}'s daemon to start", up, STARTUP)
        self.port, self.token = got["port"], got["token"]

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        """Stop the daemon, for good, and take any fault off its requests."""
        self.stop()
        if self.wire:
            self.wire.disarm()

    def stop(self) -> None:
        _stop_group(self.proc, grace=60.0)
        self.proc = None
        # The private tmux server holds every agent pane this installation started.
        subprocess.run(["tmux", "-L", self.tmux_socket, "kill-server"], env=clean_env(), capture_output=True)

    def call(self, method: str, path: str, body: dict | None = None, ok: tuple[int, ...] = (200,),
             query: dict | None = None) -> dict | list:
        """A daemon route, as the app calls it (its bearer token)."""
        from urllib.parse import urlencode

        url = f"http://{LOCAL}:{self.port}/v1{path}" + (f"?{urlencode(query)}" if query else "")
        status, got = http(method, url, self.token, body)
        if status not in ok:
            raise Failed(f"{self.person.name} {method} {path}: HTTP {status} {json.dumps(got)[:800]}")
        return got

    def try_call(self, method: str, path: str, body: dict | None = None, query: dict | None = None):
        from urllib.parse import urlencode

        url = f"http://{LOCAL}:{self.port}/v1{path}" + (f"?{urlencode(query)}" if query else "")
        return http(method, url, self.token, body)


def _own_chain() -> set[int]:
    """This process and its ancestors (a `uv run cleanup.py <run dir>` names the run dir too)."""
    got = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True)
    parent = {}
    for line in got.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parent[int(parts[0])] = int(parts[1])
    chain, pid = set(), os.getpid()
    while pid and pid not in chain:
        chain.add(pid)
        pid = parent.get(pid, 0)
    return chain


def _run_processes(run_dir: Path) -> list[int]:
    """Processes whose command line names the run dir, other than this one and its parents."""
    mine = _own_chain()
    got = subprocess.run(["ps", "-ww", "-axo", "pid=,command="], capture_output=True, text=True)   # untruncated
    out = []
    for line in got.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if str(run_dir) in command and pid.isdigit() and int(pid) not in mine:
            out.append(int(pid))
    return out


def _drain(run_dir: Path) -> None:
    """Stop every process still running in the run dir (agents' CLIs exiting after their tmux
    server went, a worker's subprocess): SIGTERM, then SIGKILL what is left after a grace."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        left = _run_processes(run_dir)
        for pid in left:
            try:
                os.kill(pid, sig)  # posix-only: the harness finds processes with ps and uses SIGKILL
            except ProcessLookupError:
                pass
        if not left:
            return
        try:
            until("the run's processes to exit", lambda: not _run_processes(run_dir), 30.0)
            return
        except Failed:
            continue


def tmux_sockets(tag: str) -> list[str]:
    """The run's private tmux servers still listening (their sockets are named pe2e-<tag>-<person>)."""
    folder = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"
    if not folder.is_dir():
        return []
    alive = []
    for sock in sorted(folder.glob(f"pe2e-{tag}-*")):
        got = subprocess.run(["tmux", "-L", sock.name, "list-sessions"], env=clean_env(), capture_output=True)
        if got.returncode == 0:
            alive.append(sock.name)
        else:
            sock.unlink(missing_ok=True)          # a dead server's socket file
    return alive


# -- a run ----------------------------------------------------------------------------------------


class Run:
    """The run directory and everything started in it; ``close`` stops and removes all of it."""

    def __init__(self, base: Path | None, web: Path, people: list[Person], store: str, keep: bool = False,
                 real_smtp: bool = False) -> None:
        self.tag = uuid.uuid4().hex[:8]
        parent = base or cache_dir() / "runs"
        # Short: each installation's Unix socket lives at <dir>/people/<name>/home/daemon.sock (SOCKET_PATH_MAX).
        self.dir = (parent / f"run-{self.tag}").resolve()
        self.web, self.people, self.store_kind, self.keep = web, people, store, keep
        self.real_smtp = real_smtp        # Workspace SMTP with the person's credentials instead of the run's Mailpit
        self.mailpit: Mailpit | None = None
        self.dynamo: DynamoLocal | None = None
        self.server: WebServer | None = None
        self.repo: TestRepo | None = None
        self.installs: dict[str, Installation] = {}
        self.leftovers: list[str] = []
        self.libraries: dict[str, WebServer] = {}           # extra Libraries a case started, by name
        self.extra: dict[str, Installation] = {}             # extra installations a case started, by key

    def library(self, name: str, ownership: str) -> WebServer:
        """Another Library in this run (started once, stopped at close): ``ownership="off"`` is a server
        from before plan ownership. Its accounts, org and store are its own."""
        if name not in self.libraries:
            lib = WebServer(self.dir, self.web, self.people, self.dynamo, name=name, ownership=ownership,
                            mailpit=self.mailpit)
            self.libraries[name] = lib
            lib.start()
        return self.libraries[name]

    def brindle_at(self, ref: str) -> Path:
        """brindle's ``src`` at git ``ref`` (an older brindle), unpacked into the run dir once."""
        import io
        import tarfile

        dest = self.dir / "brindle-at" / re.sub(r"[^A-Za-z0-9._-]", "_", ref)
        if not (dest / "src" / "brindle").is_dir():
            got = subprocess.run(["git", "-C", str(BRINDLE_ROOT), "archive", "--format=tar", ref, "src"],
                                 capture_output=True)
            if got.returncode != 0:
                raise Blocked(f"couldn't read brindle at {ref}: {got.stderr.decode(errors='replace')[-300:]}")
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tar:
                tar.extractall(dest, filter="data")
        return dest / "src"

    def install(self, key: str, person: str, server: "WebServer", source: Path | None = None) -> Installation:
        """Another installation of ``person`` (started once, stopped at close), on ``server``, running
        brindle from ``source`` (default: this checkout)."""
        if key not in self.extra:
            p = next(x for x in self.people if x.name == person)
            inst = Installation(p, self.dir / "extra" / key, server, brindle_python(), self.tag,
                                log_dir=self.dir / "logs", source=source)
            inst.prepare(self.repo)
            self.extra[key] = inst
            inst.start()
        return self.extra[key]

    def open(self, people: list[str] | None = None) -> None:
        if self.dir.exists():
            raise Blocked(f"run dir {self.dir} already exists")
        require_claude_home()
        (self.dir / "logs").mkdir(parents=True)
        # Whose run this is, so cleanup.py with no arguments leaves a run in progress alone.
        (self.dir / OWNER).write_text(f"{os.getpid()}\n")
        if self.real_smtp:
            if not os.environ.get("BRINDLE_SMTP_PASSWORD"):
                raise Blocked("--real-smtp needs BRINDLE_SMTP_PASSWORD (the Workspace app password) in the environment")
        else:
            self.mailpit = Mailpit(self.dir, self.tag)
            self.mailpit.start()
        if self.store_kind == "dynamodb-local":
            self.dynamo = DynamoLocal(self.dir)
            self.dynamo.start()
        self.server = WebServer(self.dir, self.web, self.people, self.dynamo, mailpit=self.mailpit)
        self.server.start()
        self.repo = TestRepo(self.dir)
        self.repo.create()
        python = brindle_python()
        for p in self.people:
            if people is not None and p.name not in people:
                continue
            inst = Installation(p, self.dir / "people" / p.name, self.server, python, self.tag,
                                log_dir=self.dir / "logs")
            inst.prepare(self.repo)
            self.installs[p.name] = inst
        for inst in self.installs.values():
            inst.start()

    def close(self) -> list[str]:
        """Stop everything and remove the run dir; returns what could not be cleaned (empty when nothing is left)."""
        for inst in [*self.installs.values(), *self.extra.values()]:
            inst.close()
        for lib in self.libraries.values():
            lib.stop()
        if self.server:
            self.server.stop()
        if self.dynamo:
            self.dynamo.stop()
        if self.mailpit:
            self.mailpit.stop()
        _drain(self.dir)
        self._forget_in_claude_home()
        if not self.keep:
            shutil.rmtree(self.dir, ignore_errors=True)
            if self.dir.exists():
                self.leftovers.append(f"run dir {self.dir} could not be removed")
        self.leftovers += self.check_clean()
        return self.leftovers

    def _forget_in_claude_home(self) -> None:
        """Claude Code's records of the run's folders in the shared Claude home: its
        transcripts folder per working directory, and its per-folder entries in
        .claude.json (through brindle's own locked writer for that file)."""
        home = claude_home()
        prefix = dashed(self.dir)
        projects = home / "projects"
        if projects.is_dir():
            for d in projects.iterdir():
                if d.name.startswith(prefix):
                    shutil.rmtree(d, ignore_errors=True)
        config = home / ".claude.json"
        if not config.exists():
            return
        script = (
            "import sys\n"
            "from brindle import providers\n"
            "run = sys.argv[1]; path = sys.argv[2]\n"
            "def forget(data):\n"
            "    for key in [k for k in (data.get('projects') or {}) if k == run or k.startswith(run + '/')]:\n"
            "        del data['projects'][key]\n"
            "with providers._config_lock():\n"
            "    providers._update_config(path, forget, lock_path=path)\n")
        python = brindle_python()
        # brindle's lock file lives in BRINDLE_HOME: a run-local one, never the person's ~/.brindle.
        # (_update_config re-reads the file and never drops a write Claude Code made meanwhile.)
        env = {**clean_env(), "BRINDLE_HOME": str(self.dir / "cleanup-home"),
               "BRINDLE_NO_ACTIVE_PING": "1", "PYTHONPATH": str(BRINDLE_ROOT / "src")}
        for run_path in {str(self.dir), os.path.realpath(self.dir)}:
            got = subprocess.run([python, "-c", script, run_path, str(config)], env=env,
                                 capture_output=True, text=True)
            if got.returncode != 0:
                self.leftovers.append(f"couldn't clear {config} entries under {run_path}: {got.stderr.strip()[-300:]}")

    @classmethod
    def sweep(cls, run_dir: Path) -> list[str]:
        """Clean up a run that ended without its own clean-up (killed, or --keep): its
        private tmux servers, every process started in its folder, the Claude records
        of its folders, and the folder. Returns what is still left."""
        run_dir = run_dir.resolve()
        run = cls.__new__(cls)
        run.dir, run.keep, run.installs, run.leftovers = run_dir, False, {}, []
        run.tag = run_dir.name.rsplit("-", 1)[-1]
        # A daemon's command line doesn't name the run dir: its daemon.json gives its pid, which is
        # stopped only while that pid is still one of this harness's pinned daemons.
        for info in [*run_dir.glob("people/*/home/daemon.json"), *run_dir.glob("extra/*/home/daemon.json")]:
            try:
                pid = int(json.loads(info.read_text()).get("pid") or 0)
            except (ValueError, OSError):
                continue
            got = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
            if pid and "keys.PINNED_KEYS" in got.stdout:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        for sock in tmux_sockets(run.tag):
            subprocess.run(["tmux", "-L", sock, "kill-server"], env=clean_env(), capture_output=True)
        # A Mailpit run through docker: its container is named after the run (the mailpit program names the
        # run dir on its command line, so _drain stops it).
        docker = find_docker() if (run_dir / "logs" / "mailpit.log").exists() else None
        if docker is not None:
            env = {**clean_env(), "PATH": os.pathsep.join([str(docker.parent), os.environ.get("PATH", "")])}
            subprocess.run([str(docker), "rm", "-f", f"pe2e-mailpit-{run.tag}"], env=env, capture_output=True)
        _drain(run_dir)
        run._forget_in_claude_home()          # after Claude Code has exited, so it can't write them again
        shutil.rmtree(run_dir, ignore_errors=True)
        return run.leftovers + run.check_clean()

    def check_clean(self) -> list[str]:
        """What of this run is still on the machine."""
        left = []
        if self.dir.exists() and not self.keep:
            left.append(f"run dir {self.dir}")
        # Every private tmux server of the run still up; a stopped server's leftover socket file is removed.
        left += [f"tmux server -L {s} still running" for s in tmux_sockets(self.tag)]
        mailpit = getattr(self, "mailpit", None)
        if mailpit is not None and mailpit.container_running():
            left.append(f"Mailpit container {mailpit.container} still running")
        mine = _own_chain()
        got = subprocess.run(["ps", "-ww", "-axo", "pid=,command="], capture_output=True, text=True)
        for line in got.stdout.splitlines():
            pid = line.strip().partition(" ")[0]
            if str(self.dir) in line and pid.isdigit() and int(pid) not in mine:
                left.append(f"process still running: {line.strip()[:200]}")
        home = claude_home()
        prefix = dashed(self.dir)
        if (home / "projects").is_dir() and any(d.name.startswith(prefix) for d in (home / "projects").iterdir()):
            left.append(f"Claude transcripts for the run under {home / 'projects'}")
        config = home / ".claude.json"
        if config.exists():
            try:
                keys = (json.loads(config.read_text()).get("projects") or {}).keys()
            except ValueError:
                keys = []
            stale = [k for k in keys if k.startswith(str(self.dir)) or k.startswith(os.path.realpath(self.dir))]
            if stale:
                left.append(f"{len(stale)} entries for run folders in {config}")
        return left
