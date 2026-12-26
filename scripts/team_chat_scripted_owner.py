"""The owner's daemon with a real supervisor session, for the browser journeys that need one.

scripts/team_chat_browser_journey.py runs each daemon with ``--no-socket`` and no model, so no screen that
needs a session on the owner's machine is reached: a permission card from a local hold (UC-24), a Told-by
card in a session's view (UC-65), the line a Claude Code terminal shows for a delivered note (UC-66), a
session an accepted work request starts (UC-41). A journey whose spec journeys.json names under
``scripted_claude`` gets, in its run's folder, an owner daemon (``ScriptedOwner``):

- listening on its Unix socket too, where a hook's hold routes are (brindle.daemon.holds), with a tmux
  server of its own for its sessions' panes;
- with Claude Code replaced by scripts/scripted_claude.py, which replays that script of
  tests/fixtures/scripted_claude/ (BRINDLE_CLAUDE_BIN), signed in and past its first-run screens as the
  app records them, and with brindle's hooks run by this checkout's brindle.

The spec starts a session with the driver's ``/claude-session`` (``claude_session``). Only the model is
faked: the launch, the hooks, the holds and the mail are brindle's own.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import team_chat_e2e as tc

SCRIPTS = tc.ROOT / "tests" / "fixtures" / "scripted_claude"
STAND_IN = Path(__file__).resolve().parent / "scripted_claude.py"
ORIGINS = "origins"         # in a run's folder: the bare repositories standing in for github.com
# The git remote helper a stand-in origin is fetched through, ``git-remote-journey <remote> <url>``: it serves
# https://<address>.git from ORIGINS/<address>.git. The plan-parts journey also publishes to its bare repo.
REMOTE_HELPER = """#!/bin/sh
while read -r line; do
  case "$line" in
    capabilities) printf 'connect\\n\\n' ;;
    "connect git-upload-pack") echo; exec git upload-pack {origins}/"${{2#https://}}" ;;
    {receive}
    "") exit 0 ;;
    *) exit 1 ;;
  esac
done
"""


def _program(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


def _git(cwd: Path, *args: str, input: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), input=input, check=True, capture_output=True,
                          text=True).stdout.strip()


def stand_in_origin(repo: Path, address: str, work: Path) -> None:
    """Give ``repo``, new and on ``main``, the origin ``https://<address>.git``, which is what ``git remote
    get-url origin`` prints, served by a bare repository in the run's folder ``work``, and leave it as a clone
    would be, its ``main`` the origin's (one empty commit). ``remote.origin.vcs`` has git fetch it through
    REMOTE_HELPER (on a ScriptedOwner's PATH) instead of over HTTPS; url.insteadOf would change what get-url
    prints. Without the helper a fetch fails on this machine."""
    bare = work / ORIGINS / f"{address}.git"
    if not bare.exists():
        # Built aside and renamed into place: neither another request nor a build after a failed one sees half.
        built = bare.with_name(f"{bare.name}.{uuid.uuid4().hex}")
        built.mkdir(parents=True)
        try:
            _git(built, "init", "-q", "--bare")
            commit = _git(built, "-c", "user.name=Origin", "-c", "user.email=origin@example.com", "commit-tree",
                          _git(built, "mktree", input=""), "-m", "Initial commit")
            _git(built, "update-ref", "refs/heads/main", commit)
            try:
                built.rename(bare)
            except OSError:
                if not bare.exists():       # else another request put it there first
                    raise
        finally:
            shutil.rmtree(built, ignore_errors=True)
    _git(repo, "remote", "add", "origin", f"https://{address}.git")
    _git(repo, "config", "remote.origin.vcs", "journey")
    _git(repo, "fetch", "-q", str(bare), "+refs/heads/main:refs/remotes/origin/main")
    _git(repo, "update-ref", "refs/heads/main", "refs/remotes/origin/main")


class ScriptedOwner(tc.Daemon):
    """The owner's daemon, its socket on and Claude Code scripted (``script``, a name in SCRIPTS).
    ``server`` None: a daemon signed in to nothing. ``tmux``: its sessions' tmux server (default: one of
    its own), stopped with it."""

    def __init__(self, name: str, server: tc.Server | None, work: Path, script: str,
                 tmux: str | None = None) -> None:
        super().__init__(name, server, work)
        self.tmux = tmux or f"team-chat-journey-{uuid.uuid4().hex[:8]}"
        self.bin = work / f"bin-{name}"
        self.bin.mkdir()
        q = shlex.quote
        # Its errors go to the run's folder, beside the daemons' logs.
        self.claude = _program(self.bin / "claude", f"#!/bin/sh\nexec {q(sys.executable)} {q(str(STAND_IN))} "
                               f"--script {q(str(SCRIPTS / f'{script}.json'))} \"$@\" "
                               f"2>>{q(str(work / f'claude-{name}.log'))}\n")
        # brindle's hook commands name the brindle on PATH when this Python is a worktree's
        # (providers.engine_invocation): this checkout's, never another install.
        _program(self.bin / "brindle", f"#!/bin/sh\nPYTHONPATH={q(str(tc.ROOT / 'src'))} "
                                       f"exec {q(sys.executable)} -P -m brindle \"$@\"\n")
        origins = q(str(work / ORIGINS))
        receive = ('"connect git-receive-pack") if [ "$2" = https://github.com/acme/plan-parts.git ]; then '
                   f'echo; exec git receive-pack {origins}/github.com/acme/plan-parts.git; fi; exit 1 ;;'
                   if script == "plan-parts" else "")
        _program(self.bin / "git-remote-journey", REMOTE_HELPER.format(origins=origins, receive=receive))
        _program(self.bin / "gh", "#!/bin/sh\nexit 1\n")     # it would ask github.com about these addresses

    def env(self) -> dict:
        env = super().env()
        env.update({"BRINDLE_CLAUDE_BIN": str(self.claude), "BRINDLE_TMUX_SOCKET": self.tmux,
                    "PATH": f"{self.bin}{os.pathsep}{env.get('PATH', '')}"})
        return env

    def start(self) -> None:
        """``brindle daemon --tcp``, its socket on; with a server, through team_chat_e2e's launcher."""
        launch = ([sys.executable, "-c", tc.LAUNCHER, str(Path(tc.__file__).resolve().parent),
                   str(self.server.seed_path)] if self.server is not None else [sys.executable, "-m", "brindle"])
        log = open(self.work / f"daemon-{self.name}.log", "w")
        self.proc = subprocess.Popen([*launch, "daemon", "--tcp"], env=self.env(), stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True, cwd=str(self.home))

    def ready(self) -> None:
        super().ready()
        # Claude Code's first-run notes, accepted as the app's preflight card records them.
        self.api("POST", "/providers/claude/consent", {"id": "claude.onboarding", "accept": True})

    def stop(self) -> None:
        super().stop()
        subprocess.run(["tmux", "-L", self.tmux, "kill-server"], capture_output=True, check=False)


def daemons(script: str | None, *, both: bool = False) -> Callable[[str, tc.Server, Path], tc.Daemon]:
    """Use the named script for the owner, and also for the member if both start sessions."""
    if script is None:
        return tc.Daemon
    return lambda name, server, work: (ScriptedOwner(name, server, work, script) if name == "owner" or both
                                       else tc.Daemon(name, server, work))


def claude_session(owner: tc.Daemon, body: dict) -> dict:
    """A supervisor session on the owner's daemon (``POST /v1/sessions``, as the app starts one), in a
    checkout of its own whose origin is github.com/acme/search (stand_in_origin), linked to the channel
    ``conv`` if given:
    ``{"agent": <its id>}``. Its Claude Code is the stand-in, replaying the owner's script."""
    if not isinstance(owner, ScriptedOwner):
        raise tc.Failed("no scripted Claude Code: name a script for this spec under scripted_claude in "
                        "journeys.json")
    root = owner.work / f"claude-{uuid.uuid4().hex[:6]}"
    root.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "Owner"],
                 ["config", "user.email", "owner@example.com"]):
        _git(root, *args)
    stand_in_origin(root, "github.com/acme/search", owner.work)
    if body.get("conv"):
        owner.api("PUT", f"/chat/conversations/{body['conv']}/links", {"repos": [str(root)]})
    got = owner.api("POST", "/sessions", {"repo": str(root), "provider": "claude",
                                          "prompt": body.get("prompt") or "Run the migration on staging"})
    return {"agent": got["id"], "repo": str(root)}


@contextlib.contextmanager
def app_on_stream(daemon: tc.Daemon) -> Iterator[None]:
    """An app on ``daemon``'s event stream (``/v1/events``, its token the first frame), where a browser
    journey has the app itself: a hook holds a request only while an app is there to answer it."""
    sock = socket.create_connection((tc.LOCAL, daemon.port))
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /v1/events HTTP/1.1\r\nHost: {tc.LOCAL}:{daemon.port}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = sock.recv(4096).split(b"\r\n", 1)[0]
        if b" 101" not in head:
            raise tc.Failed(f"the event stream refused: {head!r}")
        token, mask = daemon.token.encode(), os.urandom(4)
        size = bytes([0x80 | len(token)]) if len(token) < 126 else bytes([0xFE]) + len(token).to_bytes(2, "big")
        sock.sendall(bytes([0x81]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(token)))
        threading.Thread(target=_drain, args=(sock,), daemon=True).start()
        yield
    finally:
        sock.close()


def _drain(sock: socket.socket) -> None:
    """What the stream sends, read and dropped, so the daemon's sends never back up."""
    with contextlib.suppress(OSError):
        while sock.recv(65536):
            pass
