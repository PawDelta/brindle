import base64
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

import pro_fixtures
from pro_fixtures import signing_key  # noqa: F401 - fixture

from brindle import (
    active_ping, agents, cli, config, cull, debuglog, filelock, login_shell_env, procs, sidebar_follow, spawn,
    telemetry_region, tmux, usage_events, wake_event,
)
from brindle.daemon import lifecycle, peer
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.pro import auth

SEND_IN_BACKGROUND = active_ping.send_in_background     # the real dispatcher, before `ping` queues it
LAUNCH_ACTIVE_PING = cli._launch_active_ping
SCHEDULE_FUNNEL = active_ping.schedule_funnel           # the funnel's real sender thread, likewise
STDERR_IS_TERMINAL = getattr(cli, "_stderr_is_terminal", None)  # the real check, before `ping` stands in a terminal
STDOUT_IS_TERMINAL = getattr(cli, "_stdout_is_terminal", None)
CODING_AGENT_ANCESTOR = getattr(cli, "_coding_agent_ancestor", None)    # the real ancestry check, likewise
AGENT_CALLER = peer.agent_caller        # the real brindle-agent check, before `ping` passes every caller
WAIT = 5.0      # seconds a coordination step may take before the test fails there
# ... and an answer from the daemon over a real socket: a slow Windows CI machine took 14.7 s over a test that takes 0.6.
ANSWER_WAIT = 6 * WAIT
HEADERS = {"Content-Type": "application/json", "User-Agent": "brindle"}
BASE = "https://pro.example/api/brindle/v1"     # the backend the ping fixture's sends go to


_MY_UID = os.getuid() if hasattr(os, "getuid") else 1000     # Windows has no uid: a stand-in for a faked process table
# A case that needs settings exported from the login shell (login_shell_env.load).
NO_LOGIN_SHELL = pytest.mark.skipif(sys.platform == "win32", reason="Windows: no login shell to read")


def seen():
    """The app's record of the notice it showed, for the engine's current policy."""
    return {"notice_seen": True, "policy_version": active_ping.POLICY_VERSION}


class Clock:
    """The day the ping sees, and the time: midnight of that day plus ``seconds``."""

    def __init__(self):
        self.day, self.seconds = date(2026, 11, 28), 0.0
        self.zone = timezone.utc

    def now(self):
        return datetime.combine(self.day, datetime.min.time(), self.zone).timestamp() + self.seconds


def _identified(app):
    """``app`` as reached on the daemon's Unix socket, by this process."""
    async def call(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope[peer.PEER_PID] = os.getpid()
        await app(scope, receive, send)

    return call


def _kept(argv, kwargs) -> int:
    """A copy of the reservation a helper's launch hands over (cli._launch_active_ping),
    kept past the command's own close: its descriptor, or on Windows its handle."""
    if "pass_fds" in kwargs:
        return os.dup(kwargs["pass_fds"][0])
    import _winapi

    me = _winapi.GetCurrentProcess()
    handle = int(argv[argv.index("_active-ping") + 1])
    return _winapi.DuplicateHandle(me, handle, me, 0, False, _winapi.DUPLICATE_SAME_ACCESS)


def _copy(fd: int) -> int:
    """A copy of reservation ``fd`` for a helper run in this process: its
    descriptor, or on Windows its handle (what _taken_over is handed)."""
    if sys.platform != "win32":
        return os.dup(fd)
    import _winapi
    import msvcrt

    me = _winapi.GetCurrentProcess()
    return _winapi.DuplicateHandle(me, msvcrt.get_osfhandle(fd), me, 0, False, _winapi.DUPLICATE_SAME_ACCESS)


def _run_as_helper(args: list[str]) -> None:
    """Run, in this process, the helper a command handed ``args`` (the first a
    ``_kept``/``_copy`` of its reservation). On Windows a lock is its
    process's own, let go once the command's process closes the file: here
    the copy keeps the command's lock, so it is let go first, as the
    command's exit would, and the helper takes it over."""
    if sys.platform == "win32":
        import _winapi
        import msvcrt

        me = _winapi.GetCurrentProcess()
        fd = msvcrt.open_osfhandle(_winapi.DuplicateHandle(me, int(args[0]), me, 0, False,
                                                           _winapi.DUPLICATE_SAME_ACCESS), os.O_RDWR)
        try:
            filelock.release(fd)
        finally:
            os.close(fd)
    active_ping._main(args)


def _let_go(kept: int) -> None:
    """Close a copy ``_kept`` made that no helper took."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CloseHandle(kept)
    else:
        os.close(kept)


REAL_WAIT = active_ping._wait
REAL_HTTPS = active_ping.http.client.HTTPSConnection


# What a coding agent that runs these tests may have set (and a person's terminal hasn't).
AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CURSOR_AGENT", "AI_AGENT", "GEMINI_CLI", "QWEN_CODE",
             "OPENCODE")


@pytest.fixture
def ping(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRINDLE_NO_ACTIVE_PING")
    for name in ("DO_NOT_TRACK", "BRINDLE_AIRGAP", "BRINDLE_SIDEBAR_ROOT", *active_ping.CI_ENV,
                 *login_shell_env.PROXIES, *login_shell_env.HOST_LISTS):
        monkeypatch.delenv(name, raising=False)
    # A person's terminal, not an agent's (the tests may run under one).
    for name in [n for n in os.environ if n in AGENT_ENV or n.startswith("CODEX_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(login_shell_env, "_values", {})
    # A person at a terminal runs the commands (CliRunner captures both streams).
    monkeypatch.setattr(cli, "_stderr_is_terminal", lambda: True, raising=False)
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: True, raising=False)
    monkeypatch.setattr(cli, "_in_foreground", lambda fd: True)
    # ... with no coding agent among the command's ancestors (pytest's may be one).
    monkeypatch.setattr(cli, "_coding_agent_ancestor", lambda: None, raising=False)
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", BASE)
    monkeypatch.setenv("BRINDLE_PRO_TOKEN", "unrelated-account-token")
    # The daemon read the login shell's opt-outs, and it set none.
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", True)
    # A region with no opt-in to give (the region tests set theirs).
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)

    clock = Clock()
    monkeypatch.setattr(active_ping, "date", SimpleNamespace(today=lambda: clock.day))
    monkeypatch.setattr(active_ping, "_now", clock.now)
    requests = []
    jobs = []
    hooks = {}      # "connect", "request", "response": run as the send connects, writes, waits for the response
    replies = {}    # a route ("/forget") -> the status it answers (204 by default), or an error it raises
    response_headers = {}

    hops = []       # (the host each request connected to, the tunnel it asked for there)

    class Connection:
        def __init__(self, host, port, **kwargs):
            self.host, self.sock, self.status, self.tunnel = host, None, None, None

        def set_tunnel(self, host, port=None, headers=None):
            self.tunnel = (host, port, headers or {})

        def connect(self):
            self.sock = True
            hooks.get("connect", lambda: None)()

        def request(self, method, path, body, headers):
            if self.sock is None:       # as http.client connects on its first request
                self.connect()
            hooks.get("request", lambda: None)()
            requests.append((self.host, method, path, body, headers))
            hops.append((self.host, self.tunnel))
            self.status = replies.get("/" + path.rsplit("/", 1)[1], 204)

        def getresponse(self):
            hooks.get("response", lambda: None)()
            if isinstance(self.status, Exception):
                raise self.status
            return self

        def getheader(self, name):
            return response_headers.get(name)

        def close(self):
            pass

    monkeypatch.setattr(active_ping.http.client, "HTTPSConnection", Connection)

    def queue(*owned, **kwargs):    # a command's helper is handed its reservation (owned)
        jobs.append(lambda: active_ping.send_if_due(**kwargs))

    def helper(owned, *, count_activity=True):
        def send():
            active_ping.sync_account()
            if count_activity:
                active_ping.learn_staff()
            active_ping.send_if_due(count_activity=count_activity)

        jobs.append(send)

    # Each check reads the repos afresh (a test changes a config between two
    # steps), and none is left from another test.
    monkeypatch.setattr(active_ping, "REPO_CACHE_SECONDS", 0.0, raising=False)
    # So each check reads on a thread of its own, and on a loaded Windows runner one read can pass
    # the shipped 2 s limits and fail closed as air-gapped, or a request pass its own 3 or 5 s and
    # never be written. Limits only cost time when reached; tests of a slow mount, lock or request
    # set their own.
    for limit in ("REPO_READ_LIMIT", "LOCK_WAIT", "ACTIVE_DEADLINE", "NETWORK_DEADLINE"):
        monkeypatch.setattr(active_ping, limit, 4 * WAIT)
    monkeypatch.setattr(active_ping, "_verdicts", {}, raising=False)
    monkeypatch.setattr(active_ping._held, "pass_", None, raising=False)
    # Work a request leaves to a thread of its own (a session's first_session step) runs in drain.
    monkeypatch.setattr(active_ping, "_detach", lambda target, *args: jobs.append(lambda: target(*args)),
                        raising=False)
    monkeypatch.setattr(cli, "_launch_active_ping", helper)
    monkeypatch.setattr(active_ping, "send_in_background", queue)
    # The funnel's sender runs in drain too, its waits passing on the clock.
    monkeypatch.setattr(active_ping, "schedule_funnel", lambda: jobs.append(active_ping._send_funnel_steps))
    monkeypatch.setattr(active_ping, "_wait", lambda seconds: setattr(clock, "seconds", clock.seconds + seconds))
    # Model normal desktop calls. The caller tests replace these process probes.
    from brindle.daemon import process_probe

    executable = process_probe.executable
    monkeypatch.setattr(process_probe, "executable", lambda pid: (
        HOST_DESKTOP_APP if pid == os.getpid() else executable(pid)))
    monkeypatch.setattr(peer, "agent_caller", lambda pid: None)
    app = TestClient(_identified(build_app("token")), headers={"Authorization": "Bearer token"})

    def command(*args):
        if args:
            result = CliRunner().invoke(cli.app, args)
        else:
            workspace = SimpleNamespace(id="test", branch="test", path=tmp_path, name="test", port_base=0)
            created = SimpleNamespace(workspace=workspace, how="created", start_point="base", copied=[], setup=None)
            with monkeypatch.context() as work:
                work.setattr(cli.workspaces, "create", lambda *args, **kwargs: created)
                result = CliRunner().invoke(cli.app, ("new", "test", "--no-agent"))
        assert result.exit_code == 0, result.exception
        return result

    def drain():
        while jobs:
            jobs.pop(0)()

    return SimpleNamespace(app=app, command=command, drain=drain, requests=requests, clock=clock, hooks=hooks,
                           replies=replies, hops=hops, response_headers=response_headers)


@pytest.mark.parametrize("profile, parent_id, prompt, daemon, counted, boundary", [
    pytest.param("supervisor", None, "Take a look at the logs", True, True, None,
                 marks=pytest.mark.variant("a running daemon counts today's prompts once without crossing midnight"),
                 id="person-daemon"),
    pytest.param("supervisor", None, "Take a look at the logs", False, True, None,
                 marks=pytest.mark.variant("CLI-only use must count even without the app daemon"), id="person-cli-only"),
    pytest.param("supervisor", None, "Take a look at the logs", True, True, "sweep",
                 marks=pytest.mark.variant("a sweep after midnight still sees the last prompt"), id="midnight-sweep"),
    pytest.param("supervisor", None, "Take a look at the logs", True, False, "stale",
                 marks=pytest.mark.variant("opening the app later the next day must not count an old CLI prompt"),
                 id="stale-prompt"),
    pytest.param("supervisor", None, "Take a look at the logs" + agents.RESUME_NOTE, True, False, None,
                 marks=pytest.mark.variant("a fresh restart resubmits the task without a person at the keyboard"),
                 id="restart-seed"),
    pytest.param("supervisor", None, "Take a look at the logs", True, False, "claimed",
                 marks=pytest.mark.variant("a CLI command that already counted the prompt's day makes it stale"),
                 id="midnight-after-claim"),
    pytest.param("supervisor", None, "Take a look at the logs", False, True, "quiet",
                 marks=pytest.mark.variant("the quiet window can end on the next day"), id="midnight-quiet-window"),
    pytest.param("supervisor", None, "Take a look at the logs", True, True, "connect",
                 marks=pytest.mark.variant("connecting across midnight must claim the day of the write"),
                 id="midnight-connect"),
    pytest.param("supervisor", None, "Take a look at the logs", False, True, "stale-tcp",
                 marks=pytest.mark.variant("a dead daemon's reused port must not suppress the CLI-only helper"),
                 id="stale-daemon-tcp"),
    pytest.param("supervisor", None, "brindle delivered this message:\nThe logs are ready.", True, False, None,
                 marks=pytest.mark.variant("a delivered prompt must not count even without its delivery record"),
                 id="delivered"),
    pytest.param("supervisor", None, "[brindle autopilot] You have unread messages.", True, False, None,
                 marks=pytest.mark.variant("a stop-hook nudge must not count"), id="nudge"),
    pytest.param("developer", "boss", "Take a look at the logs", True, False, None,
                 marks=pytest.mark.variant("a person speaking to an interactive worker must not count"), id="worker"),
])
def test_prompt_submit_counts_supervisor_use(ping, db, tmp_path, monkeypatch, profile, parent_id, prompt, daemon,
                                          counted, boundary):
    path = str(tmp_path)
    ping.clock.zone = None
    monkeypatch.delenv("TMUX_PANE", raising=False)
    db.add_workspace(Workspace("ws", path, "main", "main", "main", None, path, None, "brindle", 0))
    db.add_agent(Agent("agent", "ws", profile, "claude", parent_id, "interactive", "idle", "@1", None, 0))
    _set_state(notice_seen=active_ping.POLICY_VERSION)
    monkeypatch.setattr(cull, "claim", lambda now: False)
    if daemon:
        monkeypatch.setattr(active_ping, "_daemon_listening", lambda: True)
    monkeypatch.setattr(cli, "_launch_active_ping", LAUNCH_ACTIVE_PING)
    monkeypatch.setattr(active_ping, "send_in_background", SEND_IN_BACKGROUND)
    monkeypatch.setattr(active_ping, "_prompt_scheduled", None)
    pending = []
    senders = []
    finished = set()
    thread_start, thread_alive = threading.Thread.start, threading.Thread.is_alive
    popen = subprocess.Popen

    def start_thread(thread):
        if thread.name == "brindle-active-ping-cli":
            senders.append(thread)
        else:
            thread_start(thread)

    def is_alive(thread):
        return thread not in finished if thread in senders else thread_alive(thread)

    def launch(argv, *args, **kwargs):
        if isinstance(argv, list) and "_active-ping" in argv:
            pending.append([str(_kept(argv, kwargs)), *argv[-2:]])
            return SimpleNamespace()
        return popen(argv, *args, **kwargs)

    admit = spawn._admit

    def admission_blocked(end, deadline, skip, what, start_anyway=False):
        if start_anyway:
            raise spawn.Busy("no capacity for an admitted process")
        return admit(end, deadline, skip, what, start_anyway=start_anyway)

    monkeypatch.setattr(threading.Thread, "start", start_thread)
    monkeypatch.setattr(threading.Thread, "is_alive", is_alive)
    monkeypatch.setattr(subprocess, "Popen", launch)
    if boundary in ("sweep", "claimed", "quiet", "connect", "stale"):
        ping.clock.seconds = 86399
    if boundary == "stale-tcp":
        socket = active_ping.socket
        original_socket = socket.socket
        daemon_listening = active_ping._daemon_listening

        @contextmanager
        def local_socket(family, kind):
            if family == socket.AF_INET:
                yield SimpleNamespace(setblocking=lambda blocking: None, connect_ex=lambda address: 0)
            else:
                with original_socket(family, kind) as sock:
                    yield sock

        def probe_stale_listener():
            with monkeypatch.context() as probe:
                probe.setattr(lifecycle, "read_info", lambda: {"pid": 1234, "port": 54321, "socket": None})
                probe.setattr(procs, "alive", lambda pid: False)
                probe.setattr(socket, "socket", local_socket)
                return daemon_listening()

        monkeypatch.setattr(active_ping, "_daemon_listening", probe_stale_listener)
    if boundary == "connect":
        monkeypatch.setattr(active_ping, "_delay", lambda app: 0)

        def cross_midnight():
            ping.clock.day += timedelta(days=1)
            ping.clock.seconds = 0
            del ping.hooks["connect"]

        ping.hooks["connect"] = cross_midnight
    if boundary == "quiet":
        quiet_end = ping.clock.now() + 300
        _set_state(quiet_until=quiet_end)
        monkeypatch.setattr(active_ping, "_delay", lambda app: 0)

        def advance(seconds):
            days, ping.clock.seconds = divmod(ping.clock.seconds + seconds, 86400)
            ping.clock.day += timedelta(days=int(days))

        monkeypatch.setattr(active_ping, "_wait", advance)

    def submit():
        before = len(ping.requests)
        with monkeypatch.context() as terminal:
            terminal.setenv("CLAUDECODE", "1")
            if not daemon and boundary is None:
                terminal.setattr(spawn, "_admit", admission_blocked)
            result = CliRunner().invoke(cli.app, ("_hook", "prompt-submit", "--agent", "agent"),
                                        input=json.dumps({"prompt": prompt}))
            assert result.exit_code == 0, result.exception
            assert len(ping.requests) == before

    try:
        submit()
        submit()
        if boundary == "claimed":
            _set_state(last_sent=ping.clock.day.isoformat())
        if boundary in ("sweep", "claimed", "stale"):
            ping.clock.day += timedelta(days=1)
            ping.clock.seconds = 12 * 60 if boundary == "stale" else 0
        if daemon:
            assert pending == []
            lifecycle._cull_sweep()
            lifecycle._cull_sweep()
            assert len(senders) == int(counted)
            for sender in senders:
                assert active_ping._prompt_scheduled is sender and sender.is_alive()
                sender.run()
                finished.add(sender)
            if boundary == "connect":
                submit()
                lifecycle._cull_sweep()
                for sender in senders[1:]:
                    sender.run()
                    finished.add(sender)
        else:
            assert len(pending) == 1
            _run_as_helper(pending.pop())
        ping.drain()
        assert [body["surface"] for body in _bodies(ping)] == (["cli"] if counted else [])
        if counted:
            assert _state()["last_sent"] == ping.clock.day.isoformat()
        if boundary == "connect":
            assert _bodies(ping)[0]["new"] is True
        if boundary == "quiet":
            assert ping.clock.now() >= quiet_end
        if boundary == "stale":
            assert db.mark("agent", active_ping._SUPERVISOR_PROMPT) is None
        lifecycle._cull_sweep()
        assert len(senders) == int(daemon and counted)
    finally:
        for args in pending:
            _let_go(int(args[0]))


@pytest.mark.parametrize("af_unix", [
    pytest.param(True, id="unix-socket-unanswered", marks=pytest.mark.variant(
        "where Unix sockets exist and the daemon's is unanswered, the probe gave up without trying the port")),
    pytest.param(False, id="no-af-unix", marks=pytest.mark.variant(
        "Windows' Python has no socket.AF_UNIX: the probe raised AttributeError before trying the port")),
])
def test_a_daemon_on_tcp_alone_is_found_listening(monkeypatch, af_unix):
    """A daemon with no Unix socket (Windows') is found by its loopback port,
    a connect still in progress included (Winsock's WSAEWOULDBLOCK)."""
    import socket

    if not af_unix:
        monkeypatch.delattr(socket, "AF_UNIX", raising=False)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        monkeypatch.setattr(lifecycle, "read_info", lambda: {
            "pid": os.getpid(), "port": server.getsockname()[1], "socket": None})
        assert active_ping._daemon_listening() is True


@pytest.mark.variant("Windows: Popen refused pass_fds, so no command's helper ever started or held its reservation")
def test_a_commands_helper_holds_the_reservation_it_was_handed(monkeypatch):
    """The helper a command starts (for real) is handed the pending send's
    reservation, and holds it once the command has let go: no other command
    reserves it meanwhile. Windows hands the handle over, and the helper
    takes the lock itself."""
    import socket

    from brindle import providers

    helper = "\n".join([
        "import os, socket, sys",
        "from brindle import active_ping",
        "owned = active_ping._taken_over(int(sys.argv[sys.argv.index('_active-ping') + 1]))",
        "with socket.create_connection(('127.0.0.1', int(os.environ['RESERVATION_PROBE']))) as told:",
        "    told.sendall(b'held' if owned is not None else b'none')",
        "    told.recv(1)",     # until the test has looked
    ])
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(WAIT)
        monkeypatch.setenv("RESERVATION_PROBE", str(server.getsockname()[1]))
        monkeypatch.setattr(providers, "own_invocation", lambda flags=(): [sys.executable, "-c", helper])
        with active_ping._reserved_pending(count_activity=True) as owned:
            cli._launch_active_ping(owned)
        told, _ = server.accept()
        with told:
            told.settimeout(WAIT)
            assert told.recv(4) == b"held"
            with active_ping._reserved_pending(count_activity=True) as other:
                assert other is None
            told.sendall(b".")


def _psmux_with_clients(monkeypatch, sessions, clients):
    """psmux as brindle's runner sees it, with ``clients`` attached: list-clients
    renders each client's fields (a control client's, as psmux 3.4.0 lists the app's
    view: client_control_mode 1, its session's name, no session id), display-message
    the first pane of the session (``sessions``: name to id) that its target names."""
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    monkeypatch.setattr(tmux, "_PANE_CACHES", {})
    monkeypatch.setenv("BRINDLE_TMUX_BIN", sys.executable)      # something _tmux finds installed

    def psmux(base, args, input=None, **kwargs):
        if args[0] == "list-clients":
            rows = clients
        elif args[0] == "display-message":
            target = args[args.index("-t") + 1]       # $3:.%1 or =brindle_ws:
            name = next(n for n, s in sessions.items() if target.startswith((f"{s}:", f"={n}:")))
            rows = [{"session_name": name, "session_id": sessions[name], "pane_id": "%1"}]
        else:
            return subprocess.CompletedProcess(args, 1, "", "no server running")
        out = "".join(re.sub(r"#\{(\w+)\}", lambda m: row.get(m[1], ""), args[-1]) + "\n" for row in rows)
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(tmux, "_start", psmux)


@pytest.mark.parametrize("mux, app_view", [
    pytest.param("tmux", "%1", id="shared-pane", marks=pytest.mark.variant(
        "a supervisor pane the app has attached must not also count as CLI use")),
    pytest.param("tmux", "%2", id="cli-only-pane", marks=pytest.mark.variant(
        "an app view of a different pane must leave this supervisor's CLI activity eligible")),
    pytest.param("psmux", "brindle_ws", id="psmux-shared-session", marks=pytest.mark.variant(
        "psmux: the app's view is a control client on the supervisor's own session, with no view session")),
    pytest.param("psmux", "brindle_other", id="psmux-cli-only-session", marks=pytest.mark.variant(
        "psmux: a control client on another session must leave this supervisor's CLI activity eligible")),
])
def test_supervisor_prompt_counts_only_without_an_app_view(ping, db, tmp_path, monkeypatch, mux, app_view):
    path = str(tmp_path)
    # psmux's TMUX_PANE is %1 in every session: the supervisor's is the one in PSMUX_SESSION ($3).
    pane = "%300001" if mux == "psmux" else "%1"
    db.add_workspace(Workspace("ws", path, "main", "main", "main", None, path, None, "brindle", 0))
    db.add_agent(Agent("agent", "ws", "supervisor", "claude", None, "interactive", "idle", pane, None, 0))
    _set_state(notice_seen=active_ping.POLICY_VERSION)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(active_ping, "_daemon_listening", lambda: True)
    if mux == "psmux":
        monkeypatch.setenv("PSMUX_SESSION", "brindle_ws")
        # A person's terminal on the supervisor's session is no app view.
        _psmux_with_clients(monkeypatch, {"brindle_ws": "$3", "brindle_other": "$0"}, [
            {"pane_id": "%1", "session_name": app_view, "client_control_mode": "1"},
            {"pane_id": "%1", "session_name": "brindle_ws", "client_control_mode": "0"},
        ])
    else:
        monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())      # tmux's, on Windows too
        run_tmux = tmux._tmux

        def tmux_with_view(*args, **kwargs):
            if args[0] == "list-clients":
                clients = [(app_view, "brindle-view-session", "99"), ("%1", "cli", "100")]
                columns = 3 if "#{client_activity}" in args[-1] else 2
                return SimpleNamespace(returncode=0, stdout="\n".join("\t".join(row[:columns]) for row in clients))
            return run_tmux(*args, **kwargs)

        monkeypatch.setattr(tmux, "_tmux", tmux_with_view)
    agents.handle_hook(db, "agent", "prompt-submit", {"prompt": "Take a look at the logs"})
    assert bool(db.marks_of_kind(active_ping._SUPERVISOR_PROMPT)) is (app_view not in ("%1", "brindle_ws"))


@pytest.mark.skipif(sys.platform != "win32", reason="the app's view on psmux, a control client, needs real psmux")
@pytest.mark.variant("real psmux lists the app's control client as the psmux stand-in rows above assume")
def test_psmux_lists_the_apps_control_client_as_its_view(tmp_path, monkeypatch):
    import queue

    from brindle.daemon import pty_view

    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(pty_view, "own_servers", lambda: {tmux.current_server()})
    session = "brindle_app_view"
    tmux.ensure_session(session, str(tmp_path), {})
    try:
        pane = tmux._tmux("display-message", "-p", "-t", f"={session}:", "#{pane_id}").stdout.strip()
        supervisor = SimpleNamespace(tmux_window=pane, tmux_server=tmux.current_server())
        assert not active_ping._app_view_attached(supervisor)
        view = pty_view.PtyView.open(tmux.current_server(), pane, 90, 25)
        try:
            posted = queue.Queue()
            view.start_reading(posted.put)
            posted.get(True, WAIT)      # its first screen: psmux has answered the client, so it is attached
            assert active_ping._app_view_attached(supervisor)
        finally:
            view.close()
    finally:
        tmux.kill_session(session)


@pytest.fixture
def cli_supervisor_prompt(ping, db, tmp_path, monkeypatch):
    path = str(tmp_path)
    db.add_workspace(Workspace("ws", path, "main", "main", "main", None, path, None, "brindle", 0))
    db.add_agent(Agent("agent", "ws", "supervisor", "claude", None, "interactive", "idle", "@1", None, 0))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    _set_state(notice_seen=active_ping.POLICY_VERSION)
    monkeypatch.setattr(active_ping, "_daemon_listening", lambda: True)

    def submit():
        agents.handle_hook(db, "agent", "prompt-submit", {"prompt": "Take a look at the logs"})

    def run_helper():
        monkeypatch.setattr(active_ping, "_daemon_listening", lambda: False)
        with active_ping._reserved_pending(count_activity=True) as owned:
            assert owned is not None
            _run_as_helper([str(_copy(owned)), "--prompt-day", ping.clock.day.isoformat()])

    return SimpleNamespace(submit=submit, run_helper=run_helper)


@pytest.mark.variant("a prompt submitted during a state write still dispatches once the lock is released")
def test_contended_prompt_reaches_the_daemon_sender_once(ping, db, cli_supervisor_prompt, monkeypatch):
    ping.clock.zone = None
    blocked = threading.Event()
    submitter = threading.Thread(target=cli_supervisor_prompt.submit)
    acquire = filelock.acquire

    def observe_contention(file, **kwargs):
        try:
            return acquire(file, **kwargs)
        except BlockingIOError:
            if threading.current_thread() is submitter:
                blocked.set()
            raise

    monkeypatch.setattr(filelock, "acquire", observe_contention)
    monkeypatch.setattr(active_ping, "send_in_background", SEND_IN_BACKGROUND)
    monkeypatch.setattr(active_ping, "_prompt_scheduled", None)
    try:
        with active_ping._locked(active_ping._state_path()):
            submitter.start()
            assert blocked.wait(WAIT)
            _set_state(rolling_counted={BASE: (ping.clock.day - timedelta(days=1)).isoformat()})
            assert db.marks_of_kind(active_ping._SUPERVISOR_PROMPT) == []
    finally:
        submitter.join(ANSWER_WAIT)     # the whole hook, slow on a busy Windows machine
    assert not submitter.is_alive()
    assert db.mark("agent", active_ping._SUPERVISOR_PROMPT) == ping.clock.day.isoformat()
    active_ping.sweep_supervisor_prompts(db)
    sender = active_ping._prompt_scheduled
    assert sender is not None
    sender.join(ANSWER_WAIT)        # its reads and locks may take 4 * WAIT each here (ping)
    assert not sender.is_alive()
    active_ping.sweep_supervisor_prompts(db)
    assert active_ping._prompt_scheduled is sender
    assert [body["surface"] for body in _bodies(ping)] == ["cli"]


@pytest.mark.variant("a long CLI-only session must still resend pending forgets and send usage")
def test_detached_prompt_drains_pending_forgets_and_usage(ping, cli_supervisor_prompt):
    old, current = "b" * 32, "a" * 32
    usage_events.count("session_started")
    ping.clock.day += timedelta(days=1)
    today = ping.clock.day.isoformat()
    _set_state(install=current, install_created=today, ping_ok=current, last_sent=today,
               forget_pending=[{"install": old, "base": BASE}])

    cli_supervisor_prompt.submit()
    cli_supervisor_prompt.run_helper()

    assert _bodies(ping, "/forget") == [{"install": old}]
    assert _bodies(ping) == []
    assert len(_bodies(ping, "/usage")) == 1


@pytest.mark.parametrize("change", [
    "withdraw",
    pytest.param("forget", marks=pytest.mark.variant("rotating the id alone discards pending prompts")),
    pytest.param("environment", marks=pytest.mark.variant("a sticky environment opt-out discards pending prompts")),
    pytest.param("repo", marks=pytest.mark.variant("turning the repo's count off discards that repo's pending prompts")),
])
def test_privacy_changes_discard_supervisor_prompts(ping, db, cli_supervisor_prompt, monkeypatch, tmp_path, change):
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    active_ping.update(enabled=True)
    _set_state(notice_seen=active_ping.POLICY_VERSION)
    cli_supervisor_prompt.submit()
    assert db.marks_of_kind(active_ping._SUPERVISOR_PROMPT)
    remaining = []
    if change == "repo":
        other = str(tmp_path.parent / "other-repo")
        db.add_workspace(Workspace("other", other, "main", "main", "main", None, other, None, "brindle", 0))
        db.add_agent(Agent("other", "other", "supervisor", "claude", None, "interactive", "idle", "@2", None, 0))
        db.set_mark("other", active_ping._SUPERVISOR_PROMPT, ping.clock.day.isoformat())
        remaining = ["other"]
    def apply_change():
        if change == "forget":
            active_ping.forget()
        elif change == "environment":
            with monkeypatch.context() as env:
                env.setenv("DO_NOT_TRACK", "1")
                active_ping.note_environment_opt_out()
        elif change == "repo":
            config.set_repo(tmp_path, "active_ping", False)
            config.set_repo(tmp_path, "active_ping", True)
        else:
            active_ping.update(enabled=False)
        active_ping.update(enabled=True, clear_environment_opt_out=True)

    if change == "withdraw":
        # Withdraw and re-enable while a detached prompt helper is waiting to send.
        wait = active_ping._wait

        def withdraw(seconds):
            monkeypatch.setattr(active_ping, "_wait", wait)
            apply_change()
            wait(seconds)

        monkeypatch.setattr(active_ping, "_wait", withdraw)
    else:
        apply_change()
    cli_supervisor_prompt.run_helper()
    assert [row["agent_id"] for row in db.marks_of_kind(active_ping._SUPERVISOR_PROMPT)] == remaining
    assert _bodies(ping) == []


@pytest.mark.parametrize("settings", [
    pytest.param({"active_ping": False}, marks=pytest.mark.variant("a repo with active_ping off makes no prompt mark")),
    pytest.param({"airgap": True}, marks=pytest.mark.variant("a repo air gap prevents hook activity")),
])
def test_prompt_hook_does_not_mark_a_repo_that_blocks_pings(db, cli_supervisor_prompt, tmp_path, settings):
    (tmp_path / ".git").mkdir()
    _repo_config(tmp_path, "config.json", settings)
    cli_supervisor_prompt.submit()
    assert db.marks_of_kind(active_ping._SUPERVISOR_PROMPT) == []


@pytest.mark.variant("each surface claims its own day, with ping v2's fields computed at send time")
def test_cli_first_run_and_app_each_ping_once_a_day_with_v2_fields_including_since(ping, monkeypatch):
    import brindle

    route = "/v1/active-ping"
    ping.response_headers["X-Rolling-Counted"] = "1"
    monkeypatch.setattr(brindle, "__version__", "0.6.9")
    monkeypatch.setattr(active_ping.platform, "system", lambda: "Linux")
    assert ping.app.get(route).json()["notice_seen"] is False
    assert ping.app.post(route + "/send", json={"surface": "app", "version": "0.7.0"}).is_success
    ping.drain()
    assert ping.requests == []

    # Let the helper send as soon as it is launched to check the notice
    # has already been saved and the state lock released.
    with monkeypatch.context() as launch:
        launch.setattr(cli, "_launch_active_ping",
                       lambda owned, **kwargs: (active_ping.learn_staff(), active_ping.send_if_due(**kwargs)))
        ping.command()
    assert ping.app.get(route).json()["notice_seen"] is True
    [(host, method, path, body, headers)] = ping.requests
    assert (host, method, path) == ("pro.example", "POST", "/api/brindle/v1/active")
    install = json.loads(body)["install"]
    assert re.fullmatch(r"[0-9a-f]{32}", install)
    assert json.loads(body) == {"install": install, "surface": "cli", "version": "0.6.9", "os": "linux",
                                "new": True, "age": "0", "signed_in": False, "since": 31}
    assert headers == HEADERS
    if os.name == "posix":      # Windows has no mode bits to read: a new file takes its folder's ACL
        assert stat.S_IMODE(active_ping._state_path().stat().st_mode) == 0o600

    assert active_ping.NOTICE not in ping.command().stderr
    for _ in range(2):      # the app's own day: once
        assert ping.app.post(route + "/send", json={"surface": "app", "version": "0.7.0"}).is_success
        ping.drain()
    assert len(ping.requests) == 2
    assert json.loads(ping.requests[1][3]) == {"install": install, "surface": "app", "version": "0.7.0",
                                               "os": "linux", "new": True, "age": "0", "signed_in": False, "since": 0}

    ping.clock.day += timedelta(days=1)
    # A version that isn't SemVer (PEP 440) is left out, never reformatted.
    ping.app.post(route + "/send", json={"surface": "app", "version": "0.7.0rc1"})
    # Midnight UTC passes while the app's ping is in flight. Its confirmation
    # belongs to the send date, and the CLI pings on the new UTC date.
    midnight = timedelta(days=1).total_seconds()
    ping.clock.seconds = midnight - 1
    ping.hooks["response"] = lambda: setattr(ping.clock, "seconds", midnight)
    ping.drain()
    del ping.hooks["response"]
    ping.command()
    ping.drain()
    assert [json.loads(b) for *_, b, _ in ping.requests[2:]] == [
        {"install": install, "surface": "app", "os": "linux", "new": False, "age": "1-7", "signed_in": False,
         "since": 1},
        {"install": install, "surface": "cli", "version": "0.6.9", "os": "linux", "new": False, "age": "1-7",
         "signed_in": False, "since": 1}]


def test_privacy_status_lists_every_field_a_ping_sends(ping):
    """Final review, item 3: `brindle privacy status` names each field the
    ping's body carries, as the notices do (the days since the previous
    count was missing)."""
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    named = {"install": "random install ID", "surface": "the app or the command line",
             "version": "brindle version", "os": "operating system family", "new": "first day",
             "age": "age range", "signed_in": "signed in", "since": "days since the install's previous count",
             "staff": "staff"}
    status = ping.command("privacy", "status").stdout
    assert [key for key in _bodies(ping)[0] if named.get(key, key) not in status] == []


@pytest.mark.parametrize("args, shown", [
    (("diff", "--help"), False),
    pytest.param(("new", "x", "--pr", "1", "--attach"), False, marks=pytest.mark.variant(
        "`new --attach` attaches to tmux, hiding the notice it used up")),
    pytest.param(("new", "x", "--pr", "1"), True, marks=pytest.mark.variant(
        "`new` without --attach must still show the notice and ping")),
])
def test_a_command_that_takes_the_screen_never_uses_up_the_notice(ping, args, shown):
    """A pager (`diff`) or a tmux attach (`new --attach`) would hide the
    notice the moment it is written: with no terminal on stdin to press
    Enter at (CliRunner's), it isn't shown or recorded, so a later command
    shows it. (Each `new` here stops at its usage error, after its trigger.)"""
    assert (active_ping.NOTICE in CliRunner().invoke(cli.app, args).stderr) is shown
    assert ping.app.get("/v1/active-ping").json()["notice_seen"] is shown


@pytest.mark.variant("each CLI route independently decides whether to count activity")
@pytest.mark.parametrize("args, active", [
    ((), True),
    (("start",), True),
    (("new", "branch"), True),
    (("supervisor",), True),
    (("continue",), True),
    (("attach",), True),
    (("handover", "--to", "branch"), True),
    (("demo",), True),
    pytest.param(("transfer",), True, marks=pytest.mark.variant("moving scratch work counts as CLI activity")),
    (("goal", "check"), True),
    (("autopilot", "check"), True),
    (("merge",), True),
    pytest.param(("sync",), True, marks=pytest.mark.variant("syncing a workspace counts as CLI activity")),
    pytest.param(("commit", "-m", "change"), True, marks=pytest.mark.variant("committing counts as CLI activity")),
    pytest.param(("push",), True, marks=pytest.mark.variant("pushing a branch counts as CLI activity")),
    pytest.param(("pr",), True, marks=pytest.mark.variant("opening a pull request counts as CLI activity")),
    pytest.param(("send", "agent", "message"), True, marks=pytest.mark.variant("messaging an agent counts as CLI activity")),
    pytest.param(("--version",), False, id="version"),
    (("--help",), False),
    (("start", "--help"), False),
    (("status",), False),
    pytest.param(("goal",), False, marks=pytest.mark.variant("viewing goal progress leaves activity unchanged")),
    pytest.param(("autopilot",), False, marks=pytest.mark.variant("the hidden autopilot alias shows progress like goal")),
    (("sessions",), False),
    (("stats",), False),
    (("login",), False),
    (("account",), False),
    (("ls",), False),
    (("doctor",), False),
    (("usage-stats",), False),
    (("permissions", "list"), False),
    (("daemon", "status"), False),
    (("app",), False),
    (("web",), False),
    (("cost", "report"), False),
    (("audit", "pubkey"), False),
    (("watch", "--once"), False),
    (("ci", "doctor"), False),
    pytest.param(("ci", "run", "--plan", "plan", "--run-token-file", "token"), False,
                 marks=pytest.mark.variant("running a CI job leaves CLI activity unchanged")),
    (("ci", "run", "--help"), False),
])
def test_only_work_commands_send_cli_activity(ping, monkeypatch, args, active):
    import typer.testing
    from typer.main import get_command

    from brindle import account, legacy

    ping.app.post("/v1/active-ping", json=seen())
    monkeypatch.setattr(legacy, "warn_once", lambda root: None)
    monkeypatch.setattr(cli, "start", lambda **kwargs: None)
    monkeypatch.setattr(account, "run", lambda *args, **kwargs: 0)
    monkeypatch.setattr(cli, "_ci_call", lambda go: None)

    command = get_command(cli.app)
    monkeypatch.setattr(typer.testing, "_get_command", lambda app: command)
    if args and args[0] in command.commands and args[0] not in {"account", "login", "ci"}:
        leaf = command.commands[args[0]]
        if args[0] in {"permissions", "daemon", "cost", "audit"}:
            leaf = leaf.commands[args[1]]
        leaf.callback = lambda **kwargs: None
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.exception
    ping.drain()
    assert bool(_bodies(ping)) is active


@pytest.mark.variant("a policy bump must hold sends until the new notice is shown")
def test_new_policy_notice_holds_sends(ping, monkeypatch):
    route = "/v1/active-ping"
    shown = seen()
    assert ping.app.post(route, json=shown).json()["notice_seen"] is True
    monkeypatch.setattr(active_ping, "POLICY_VERSION", "2027-01-15")
    assert ping.app.get(route).json()["notice_seen"] is False
    # The app still showing the old notice can't record the new one as seen.
    for stale in (shown, {"notice_seen": True}):
        refused = ping.app.post(route, json=stale)
        assert refused.status_code == 409
        assert refused.json()["policy_version"] == "2027-01-15"
    assert ping.app.get(route).json()["notice_seen"] is False
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []
    assert ping.command().stderr.strip() == active_ping.NOTICE_CHANGED
    ping.drain()
    assert len(ping.requests) == 1


def test_tool_and_internal_commands_never_show_the_notice_or_send(ping, monkeypatch):
    """Service starts, hooks, status lines and the other `_` commands, every
    daemon and privacy command: none is a person using brindle. The root and
    daemon callbacks run before a subcommand's --help is read, so --help
    reaches the real dispatch without running the command."""
    from brindle import mcp_server, redact
    from brindle.daemon import lifecycle

    import typer.testing

    monkeypatch.setattr(mcp_server, "main", lambda: None)
    monkeypatch.setattr(redact, "guard_std", lambda: None)
    monkeypatch.setattr(lifecycle, "serve", lambda **kwargs: None)
    monkeypatch.setattr(lifecycle, "leave", lambda code: None)
    # The CLI's click command built once, not for each of the 34 runs below
    # (most of this test's time, past the 10s guard on a loaded machine).
    built = typer.main.get_command(cli.app)
    monkeypatch.setattr(typer.testing, "_get_command", lambda app: built)

    tools = [*((args, {}) for args in (
        ("mcp",), ("mcp", "--check"), ("daemon",),
        *(("daemon", sub, "--help") for sub in ("status", "stop", "schema")),
        # CI's own commands, a cloud credential helper, tmux's prefix S.
        ("ci", "--help"), ("cloud-credential", "--help"), ("sidebar", "--help"),
        *((name, "--help") for name in ("_hook", "_statusline", "_after-launch", "_headless")),
        ("privacy", "status"), ("privacy", "on"))),
        # Public commands where brindle runs them: an agent's pane, the session sidebar.
        (("--version",), {"BRINDLE_AGENT_ID": "a-1"}),
        (("--version",), {"BRINDLE_PROBE": "1"}),      # the app's setup probe, the installer
        (("watch", "--help"), {sidebar_follow.SIDEBAR_ROOT_ENV: "a-root"})]

    def run(args, env):
        with monkeypatch.context() as context:
            for name, value in env.items():
                context.setenv(name, value)
            return ping.command(*args)

    for args, env in tools:
        assert active_ping.NOTICE not in run(args, env).stderr, args
        assert ping.app.get("/v1/active-ping").json()["notice_seen"] is False, args

    assert ping.command().stderr.strip() == active_ping.NOTICE
    ping.drain()
    assert len(ping.requests) == 1
    ping.clock.day += timedelta(days=1)       # a send is due again
    for args, env in tools:
        run(args, env)
    ping.drain()
    assert len(ping.requests) == 1


def test_privacy_setting_applies_to_queued_pings_and_both_clients(ping):
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()      # queues the day's send
    ping.command("privacy", "off")
    assert ping.app.get(route).json()["enabled"] is False
    assert config.user_settings()["active_ping"] is False
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []

    assert ping.app.post(route, json={"enabled": True}).json()["enabled"] is True
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


REAL_CONSENT_REQUIRED = telemetry_region.consent_required    # before `ping` stands a region in
# A system zone outside the consent countries, as the system names it: Windows by its registry key name.
US_ZONE = "Eastern Standard Time" if sys.platform == "win32" else "America/New_York"


def _region(request, monkeypatch, zone, locales):
    """This machine's zone and locale names as the region reads them, the
    region's real rule deciding; its cached answer is dropped again after."""
    monkeypatch.setattr(telemetry_region, "_system_zone", lambda: zone)
    monkeypatch.setattr(telemetry_region, "_locale_names", lambda: locales)
    monkeypatch.setattr(telemetry_region, "_bare_regions", lambda: [])
    monkeypatch.setattr(telemetry_region, "consent_required", REAL_CONSENT_REQUIRED)
    REAL_CONSENT_REQUIRED.cache_clear()
    request.addfinalizer(REAL_CONSENT_REQUIRED.cache_clear)


@pytest.mark.parametrize("zone, locales", [
    pytest.param("Europe/Berlin", ["en_US.UTF-8"], marks=pytest.mark.variant(
        "an EU zone sent the ping, a step or an install record before `brindle privacy on`")),
    pytest.param("America/New_York", ["en_US@rg=gbzzzz"], marks=pytest.mark.variant(
        "a UK locale region outside a UK zone still requires the opt-in")),
    # Neither the zone nor a locale region can be told: as the EU.
    pytest.param("Etc/UTC", ["C.UTF-8"], marks=pytest.mark.variant("an unknown region sent without the opt-in")),
])
def test_in_a_consent_region_nothing_goes_after_the_notice_until_privacy_on(ping, request, monkeypatch, zone,
                                                                            locales):
    route = "/v1/active-ping"
    _region(request, monkeypatch, zone, locales)
    # The app is told to show the notice though nothing may go yet.
    assert ping.app.get(route).json()["notice_due"] is True
    ping.app.post(route, json=seen())       # seen, and no consent
    status = ping.app.get(route).json()
    assert (status["notice_seen"], status["consent_required"], status["consent"]) == (True, True, None)
    assert (status["active_ping"], status["enabled"]) == (False, False)
    ping.app.post(route + "/send", json={"surface": "app", "version": "0.7.0"})
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": False}
    ping.command("privacy", "forget")       # a never-sent id: nothing to forget
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    # No ping, so no install record: no id was ever made to send.
    assert ping.requests == [] and "install" not in _state()

    ping.command("privacy", "on")
    status = ping.app.get(route).json()
    assert (status["consent"], status["consent_at"]) == ("granted", ping.clock.day.isoformat())
    ping.command()
    ping.drain()
    [body] = _bodies(ping)
    assert body["new"] is True and body["surface"] == "cli"


@pytest.mark.variant("consent granted before the first command requires the data disclosure on that command")
def test_after_privacy_on_a_consent_region_shows_the_notice_of_what_is_sent(ping, request, monkeypatch):
    """Final privacy review, finding 1 (probes/p1_eu_consent_notice.py): turned
    on before any command, the next one said "the install count is off" and
    then sent the ping."""
    _region(request, monkeypatch, "Europe/Paris", ["fr_FR.UTF-8"])
    disclosure = "data disclosure"
    monkeypatch.setattr(active_ping, "NOTICE", disclosure)
    ping.command("privacy", "on")
    assert disclosure in ping.command().stderr
    ping.drain()
    assert len(_bodies(ping)) == 1


@pytest.fixture
def accounts(ping, monkeypatch, tmp_path, signing_key):
    """Installs of one person, and a backend keeping each account's notice
    record (GET/PUT /me/privacy-notice). ``install(name, machine)``: brindle
    with its own home ``name`` on ``machine`` (its OS user's home: shared by
    every install on it). ``sign_in(who)``: as a login stores it (an
    entitlement signed for ``who``), the login's own sync of the notice
    included unless ``login=False`` (a sign-in made before)."""
    from brindle.pro import credentials

    kept = {}       # access token (the account) -> the policy version it keeps
    asked = []      # each call to the account's record
    backend = SimpleNamespace(deployed=True, policy=active_ping.POLICY_VERSION)   # the policy it publishes

    def request(method, url, form, headers):
        if not url.endswith("/me/privacy-notice"):
            return 404, {}
        asked.append(method)
        if not backend.deployed:
            return 404, {"error": "not_found"}
        who = headers["Authorization"].removeprefix("Bearer ")
        if method == "PUT":
            if form["policy_version"] != backend.policy:
                return 409, {}
            kept[who] = form["policy_version"]
        return 200, {"policy_version": kept.get(who), "seen_at": None}

    monkeypatch.setattr(auth, "UrllibTransport", lambda timeout=None: SimpleNamespace(request=request))

    def install(name, machine="one"):
        # The sign-in is the OS user's, as the keychain keeps it: every home
        # on a machine shares it, its refresh lock and its marker.
        signin = tmp_path / "machines" / machine / ".brindle" / "pro"
        monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "installs" / name))
        monkeypatch.setattr(auth, "_user_home", lambda: tmp_path / "machines" / machine)
        monkeypatch.setattr(credentials, "file_store_dir", lambda: signin)
        monkeypatch.setattr(auth, "lock_path", lambda: signin / "refresh.lock")

    def entitlement(who):
        return pro_fixtures.sign(signing_key, pro_fixtures.claims(sub=who))

    def seen_for(who):
        """What this machine keeps as seen by ``who``'s account."""
        return active_ping._account_seen(active_ping._account_id({"entitlement": entitlement(who),
                                                                  "base_url": BASE}))

    def sign_in(who, login=True):
        credentials.default_store().save({"signin": who, "refresh_token": f"r-{who}", "access_token": who,
                                          "access_expires_at": time.time() + 3600, "base_url": BASE,
                                          "entitlement": entitlement(who)})
        auth._note_signin()
        sync = getattr(active_ping, "sync_account", None)   # what `brindle account login` runs after it
        if login and sync is not None:
            sync(force=True)

    def sign_out():
        credentials.default_store().delete()
        auth._note_signin()

    return SimpleNamespace(kept=kept, asked=asked, backend=backend, install=install, sign_in=sign_in,
                           sign_out=sign_out, seen_for=seen_for)


def test_once_per_person_seen_on_another_install_with_the_same_account_is_not_shown_here(ping, accounts):
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()        # the command's helper tells the account

    accounts.install("desktop", machine="desktop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE not in ping.command().stderr
    assert ping.app.get("/v1/active-ping").json()["notice_due"] is False
    ping.drain()
    assert len(_bodies(ping)) == 2
    # Another person's account on a third machine was told nothing: shown there.
    accounts.install("work", machine="work")
    accounts.sign_in("bob")
    assert active_ping.NOTICE in ping.command().stderr


@pytest.mark.parametrize("surface", [
    pytest.param("command", marks=pytest.mark.variant(
        "a command showed the notice before the account signed in already was asked")),
    pytest.param("app", marks=pytest.mark.variant("the app's status said the notice was due before the account was asked")),
    pytest.param("login", marks=pytest.mark.variant("a login's own command showed the notice before it signed in")),
])
def test_once_per_person_signed_in_before_startup_asks_the_account_before_showing_it(ping, monkeypatch, accounts,
                                                                                    surface):
    from brindle import account as account_mod

    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    # A machine where nothing was seen yet: signed in already (an earlier
    # login), or signing in with this very command.
    accounts.install("desktop", machine="desktop")
    if surface == "login":
        monkeypatch.setattr(account_mod, "run", lambda cfg, root, args, echo: accounts.sign_in("ann") or 0)
        assert active_ping.NOTICE not in ping.command("account", "login").stderr
        # Deferred, not dropped: an account that saw nothing is shown it after its login.
        accounts.install("work", machine="work")
        monkeypatch.setattr(account_mod, "run", lambda cfg, root, args, echo: accounts.sign_in("bob") or 0)
        assert active_ping.NOTICE in ping.command("account", "login").stderr
        return
    accounts.sign_in("ann", login=False)
    if surface == "app":
        assert ping.app.get("/v1/active-ping").json()["notice_due"] is False
    else:
        assert active_ping.NOTICE not in ping.command().stderr


@pytest.mark.variant("one account's record, kept on a shared OS user, hid the notice from another account "
                     "and was told to it")
def test_once_per_person_another_account_on_this_os_user_is_not_covered_by_the_first_ones(ping, accounts):
    accounts.install("desktop", machine="desktop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE not in ping.command().stderr
    ping.drain()
    # Bob signs in to the same brindle on the same OS user: Ann's record
    # neither hides the notice from him nor is told to his account.
    accounts.sign_in("bob")
    ping.drain()
    assert "bob" not in accounts.kept
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    assert accounts.kept == {"ann": active_ping.POLICY_VERSION, "bob": active_ping.POLICY_VERSION}


@pytest.mark.parametrize("switch_at", [
    pytest.param(1, id="before-the-lookup", marks=pytest.mark.variant(
        "another sign-in's answer, got with its token, was kept as the first account's")),
    pytest.param(2, id="before-the-record", marks=pytest.mark.variant(
        "the notice seen while one account was signed in was recorded with the next sign-in's token")),
])
def test_once_per_person_a_sign_in_changed_during_the_account_request_is_not_mixed_up(ping, monkeypatch,
                                                                                     accounts, switch_at):
    if switch_at == 1:
        accounts.kept["bob"] = active_ping.POLICY_VERSION   # Bob saw it elsewhere: his answer isn't Ann's
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr     # to tell Ann's account, by the helper
    real, calls = auth.authed, []

    def another_signs_in_first(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == switch_at:     # Bob signs in (another home) after the helper read Ann's sign-in
            accounts.sign_in("bob", login=False)
        return real(*args, **kwargs)

    monkeypatch.setattr(auth, "authed", another_signs_in_first)
    ping.drain()
    if switch_at == 1:
        assert accounts.seen_for("ann") is None     # Bob's answer isn't kept as Ann's
    else:
        assert "bob" not in accounts.kept       # nothing told to Bob's account for Ann


@pytest.mark.parametrize("surface, switches", [
    pytest.param("command", "once", id="command", marks=pytest.mark.variant(
        "a command showed the notice to an account signed in while the previous one was asked")),
    pytest.param("app", "once", id="app", marks=pytest.mark.variant(
        "the app's status showed the notice to an account signed in while the previous one was asked")),
    pytest.param("command", "always", id="keeps-changing", marks=pytest.mark.variant(
        "a sign-in that kept changing while asked had the notice shown to an account never asked")),
])
def test_once_per_person_a_sign_in_changed_before_startup_lookup_asks_the_new_account(ping, monkeypatch,
                                                                                    accounts, surface, switches):
    accounts.kept["bob"] = active_ping.POLICY_VERSION       # Bob saw it on another machine
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann", login=False)                    # signed in before: nothing asked yet
    real, people = auth.authed, iter(["bob", "carol", "dan", "erin"])
    started = []

    def another_signs_in_first(*args, **kwargs):
        if switches == "always" or not started:
            started.append(True)
            accounts.sign_in(next(people), login=False)     # another home's login, before the answer
        return real(*args, **kwargs)

    monkeypatch.setattr(auth, "authed", another_signs_in_first)
    if surface == "app":
        assert ping.app.get("/v1/active-ping").json()["notice_seen"] is True
    else:
        assert active_ping.NOTICE not in ping.command().stderr
    if switches == "once":      # Bob's own account was asked in turn
        assert accounts.seen_for("bob") == active_ping.POLICY_VERSION


@pytest.mark.variant("a lookup stamped for the day kept a sign-in made since in another home from being asked")
def test_once_per_person_a_sign_in_changed_in_another_home_is_asked_the_same_day(ping, accounts):
    accounts.install("desktop", machine="desktop")
    accounts.sign_in("bob")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    accounts.install("app", machine="laptop")
    accounts.sign_in("ann")         # the app's engine asked Ann's account today
    accounts.install("cli", machine="laptop")
    accounts.sign_in("bob")         # the same day, a terminal signs Bob in instead
    accounts.install("app", machine="laptop")
    assert ping.app.get("/v1/active-ping").json()["notice_due"] is False
    assert active_ping.NOTICE not in ping.command().stderr


@pytest.mark.variant("a record the backend refused while its policy lagged the client's was never told again")
def test_once_per_person_a_record_refused_for_an_older_backend_policy_is_told_once_it_catches_up(ping, accounts):
    accounts.backend.policy = "2026-01-01"      # the client ships a policy the backend doesn't publish yet
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    assert accounts.kept == {}
    tried = len(accounts.asked)
    ping.command()
    ping.drain()
    assert len(accounts.asked) == tried         # once a day
    accounts.backend.policy = active_ping.POLICY_VERSION
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    assert accounts.kept == {"ann": active_ping.POLICY_VERSION}


@pytest.mark.variant("a backend without the endpoint (404) made every command ask again, or lost the record")
def test_once_per_person_an_account_endpoint_not_deployed_falls_back_to_the_machines_record(ping, accounts):
    accounts.backend.deployed = False
    accounts.install("app")
    accounts.sign_in("ann")
    assert active_ping.NOTICE in ping.command().stderr
    ping.drain()
    tried = len(accounts.asked)
    assert tried >= 1
    # The rest of the day: no notice, and the account isn't asked again by each command.
    for _ in range(3):
        assert active_ping.NOTICE not in ping.command().stderr
        ping.drain()
    accounts.install("cli")
    accounts.sign_in("ann")
    assert active_ping.NOTICE not in ping.command().stderr
    accounts.install("app")
    for _ in range(2):
        ping.command()
        ping.drain()
    # The second home's login, and this home once for that new sign-in.
    assert len(accounts.asked) == tried + 2
    # Deployed later: the next day's helper tells the account what was seen here.
    accounts.backend.deployed = True
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    assert accounts.kept == {"ann": active_ping.POLICY_VERSION}


@pytest.mark.parametrize("cli", [
    pytest.param("other_home", marks=pytest.mark.variant(
        "a CLI with its own BRINDLE_HOME beside the app's engine showed the notice again")),
    pytest.param("other_region", marks=pytest.mark.variant(
        "a CLI reading another region than the app's daemon (a TZ of its own) showed it again")),
])
def test_once_per_person_app_then_cli_on_one_machine_shows_it_once(ping, request, monkeypatch, accounts, cli):
    route = "/v1/active-ping"
    accounts.install("app")
    _region(request, monkeypatch, "Europe/Berlin", ["de_DE.UTF-8"])
    assert ping.app.get(route).json()["notice_due"] is True
    assert ping.app.post(route, json=seen()).json()["notice_seen"] is True
    if cli == "other_home":
        accounts.install("cli")
    else:
        _region(request, monkeypatch, US_ZONE, ["en_US.UTF-8"])
    result = ping.command()
    assert active_ping.POLICY_URL not in result.stderr
    ping.drain()
    # Outside the opt-in region, sending after the notice seen by the app is fine.
    assert len(_bodies(ping)) == (1 if cli == "other_region" else 0)


@pytest.mark.variant("the person's record kept the old policy's version, so a new policy's notice never showed "
                     "again on the person's other installs, or showed on every one of them")
def test_once_per_person_a_new_policy_version_is_shown_once_more(ping, monkeypatch, accounts):
    accounts.install("first")
    assert active_ping.NOTICE in ping.command().stderr
    accounts.install("second")
    assert active_ping.NOTICE not in ping.command().stderr
    monkeypatch.setattr(active_ping, "POLICY_VERSION", "2027-01-15")
    monkeypatch.setattr(active_ping, "NOTICE_CHANGED", "the policy changed again")
    assert "the policy changed again" in ping.command().stderr
    accounts.install("first")
    assert "the policy changed again" not in ping.command().stderr


@pytest.mark.variant("a notice seen on another install counted as this EU install's consent to send")
def test_once_per_person_an_eu_install_with_the_notice_seen_elsewhere_sends_nothing_until_opted_in(
        ping, request, monkeypatch, accounts):
    route = "/v1/active-ping"
    _region(request, monkeypatch, "Europe/Berlin", ["de_DE.UTF-8"])
    accounts.install("laptop", machine="laptop")
    accounts.sign_in("ann")
    assert ping.app.post(route, json=seen()).json()["notice_seen"] is True
    ping.drain()        # the app's engine tells the account

    accounts.install("desktop", machine="desktop")
    accounts.sign_in("ann")
    result = ping.command()
    assert active_ping.POLICY_URL not in result.stderr
    status = ping.app.get(route).json()
    assert (status["notice_seen"], status["notice_due"], status["consent"]) == (True, True, None)
    ping.app.post(route + "/send", json={"surface": "app", "version": "0.7.0"})
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    assert ping.requests == [] and "install" not in _state()

    ping.command("privacy", "on")
    ping.command()
    ping.drain()
    assert len(_bodies(ping)) == 1


@pytest.mark.variant("a US zone and locale were held for an opt-in, or shown the opt-in notice")
def test_outside_a_consent_region_the_ping_goes_after_the_notice_as_before(ping, request, monkeypatch):
    _region(request, monkeypatch, US_ZONE, ["en_US.UTF-8"])
    ping.command()
    ping.drain()
    assert len(_bodies(ping)) == 1
    status = ping.app.get("/v1/active-ping").json()
    assert (status["consent_required"], status["active_ping"], status["enabled"]) == (False, True, True)


@pytest.mark.variant("a first-use step kept from before the opt-in was sent once it was given")
def test_funnel_steps_wait_for_consent_and_those_from_before_it_are_dropped(ping, monkeypatch):
    route = "/v1/active-ping"
    # Kept from before this machine's region required the opt-in (an earlier release's).
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": True}
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    ping.app.post(route, json=seen())
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []          # held: no consent
    assert ping.app.post(route + "/funnel", json={"step": "sign_in_shown"}).json() == {"recorded": False}

    ping.app.post(route, json={"enabled": True})
    assert active_ping._unsent_steps(_state()) == {}    # from before the opt-in: dropped, never sent
    assert ping.app.post(route + "/funnel", json={"step": "signed_in"}).json() == {"recorded": True}
    ping.app.post(route + "/send")
    ping.drain()
    assert [b["step"] for b in _bodies(ping, "/funnel")] == ["signed_in"]


@pytest.mark.variant("the app's switch didn't record consent, or an opt-out kept it")
def test_an_app_opt_in_through_the_daemon_is_recorded_as_consent(ping, monkeypatch):
    route = "/v1/active-ping"
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    assert ping.app.post(route, json=seen()).json()["consent"] is None
    status = ping.app.post(route, json={"enabled": True}).json()
    assert (status["consent"], status["consent_at"]) == ("granted", ping.clock.day.isoformat())
    assert (status["active_ping"], status["enabled"]) == (True, True)
    assert (_state()["consent"], _state()["consent_at"]) == ("granted", ping.clock.day.isoformat())
    ping.app.post(route + "/send")
    ping.drain()
    [sent] = _bodies(ping)
    # Opting out later works as anywhere: the id sent is forgotten, the consent withdrawn.
    assert ping.app.post(route, json={"enabled": False}).json()["consent"] is None
    assert _bodies(ping, "/forget") == [{"install": sent["install"]}]
    assert "consent" not in _state()


@pytest.mark.variant("the app shared a notice acceptance even though a new opt-out arrived while its grant was written")
@pytest.mark.parametrize("opt_out", [
    "switch",
    pytest.param("BRINDLE_NO_ACTIVE_PING", marks=pytest.mark.variant("an environment opt-out arrived during the grant")),
])
def test_an_app_notice_acceptance_does_not_share_a_grant_overridden_by_an_opt_out(ping, monkeypatch, opt_out):
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    replace = config._replace_json

    def write(path, data):
        if path == active_ping._state_path() and data.get(active_ping.CONSENT) == active_ping.GRANTED:
            if opt_out == "switch":
                config.mark_opted_out("active_ping")
            else:
                monkeypatch.setenv(opt_out, "1")
        replace(path, data)

    monkeypatch.setattr(config, "_replace_json", write)
    status = ping.app.post("/v1/active-ping", json={**seen(), "enabled": True}).json()

    assert status["notice_seen"] is True
    assert status["enabled"] is False
    if opt_out == "switch":
        assert status["active_ping"] is False
    assert active_ping.CONSENT_NOTICE not in _state()
    assert active_ping._person()["policy_version"] == active_ping.POLICY_VERSION
    assert not active_ping._person_answered()


@pytest.mark.variant("a failed answer marker write must leave the grant in place and still purge usage counts")
def test_an_unwritable_answer_marker_does_not_prevent_purging_usage(ping, monkeypatch):
    from brindle import usage_events

    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    spool = usage_events.spool_path()
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_text(json.dumps({ping.clock.day.isoformat(): {str(Path.cwd()): {"session_started": 1}}}))
    replace = config._replace_json

    def write(path, data):
        if path == active_ping._state_path() and active_ping.CONSENT_NOTICE in data:
            raise OSError("no space left")
        replace(path, data)

    monkeypatch.setattr(config, "_replace_json", write)
    status = ping.app.post("/v1/active-ping", json={**seen(), "enabled": True, "usage_stats": False}).json()

    assert (status["consent"], status["notice_seen"]) == ("granted", True)
    assert not spool.exists()
    assert active_ping.CONSENT_NOTICE not in _state()
    assert not active_ping._person_answered()


@pytest.mark.variant("an explicit CLI forget rotates the ID under a process-wide air gap but must queue the deletion")
def test_cli_forget_queues_the_request_while_air_gapped(ping, monkeypatch):
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    monkeypatch.setenv("BRINDLE_AIRGAP", "1")

    ping.command("privacy", "forget")

    status = active_ping.status()
    assert (status["forget_pending"], status["forget_blocked"]) == (True, "airgap")
    assert _state()["install"] != old and _bodies(ping, "/forget") == []


@pytest.mark.parametrize("stream", [
    pytest.param("pipe", marks=pytest.mark.variant("setup probes pipe stderr without closing or nulling it")),
    pytest.param("closed", marks=pytest.mark.variant("a closed stderr raises on isatty")),
    pytest.param("devnull", marks=pytest.mark.variant("the app's probe sent stderr to /dev/null")),
    pytest.param("none", marks=pytest.mark.variant("pythonw and detached starts have no sys.stderr")),
    pytest.param("ci", marks=pytest.mark.variant("a CI job's log can be a terminal")),
    pytest.param("CLAUDECODE", marks=pytest.mark.variant("Claude Code can provide a terminal and still consume the notice")),
    pytest.param("CODEX_SANDBOX", marks=pytest.mark.variant("Codex runs commands in a terminal of its own")),
    pytest.param("TERM", marks=pytest.mark.variant("a terminal wrapper that says TERM=dumb")),
])
def test_only_a_terminal_can_take_the_notice(ping, monkeypatch, stream):
    """The app's setup probe (stderr piped or nulled) on a true first run: the
    notice isn't used up and nothing is sent, so a person still sees it. A CI
    job never takes it either, terminal or not, nor a coding agent or a
    terminal wrapper running the command in a terminal of its own."""
    if stream in ("ci", "CLAUDECODE", "CODEX_SANDBOX", "TERM"):
        monkeypatch.setenv(*{"ci": ("CI", "true"), "CLAUDECODE": ("CLAUDECODE", "1"),
                             "CODEX_SANDBOX": ("CODEX_SANDBOX", "seatbelt"), "TERM": ("TERM", "dumb")}[stream])
        assert cli._show_privacy_notice(active_ping.NOTICE) is False
        assert active_ping.NOTICE not in ping.command().stderr
        ping.drain()
        assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])
        return
    monkeypatch.setattr(cli, "_stderr_is_terminal", STDERR_IS_TERMINAL)
    read = None
    if stream == "none":
        err = None
    elif stream == "pipe":
        read, write = os.pipe()
        err = os.fdopen(write, "w")
    else:
        err = open(os.devnull, "w")     # noqa: SIM115 - closed below, or by the test
        if stream == "closed":
            err.close()
    saved, sys.stderr = sys.stderr, err
    try:
        # Rejected by the check itself, not by an error the trigger swallows.
        assert STDERR_IS_TERMINAL() is False
        cli._active_ping_command()
    finally:
        sys.stderr = saved
        if err is not None:
            err.close()
        if read is not None:
            os.close(read)
    ping.drain()
    assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])

    # The whole command, its stderr captured (not a terminal), likewise.
    assert active_ping.NOTICE not in ping.command().stderr
    ping.drain()
    assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])


def _repo_config(folder, filename, settings):
    (folder / ".brindle").mkdir(parents=True, exist_ok=True)
    (folder / ".brindle" / filename).write_text(json.dumps(settings))


def test_stdout_pipe_does_not_acknowledge_the_notice(ping, monkeypatch):
    # CliRunner pipes stdout, while the fixture stands in for terminal stderr.
    monkeypatch.setattr(cli, "_stdout_is_terminal", STDOUT_IS_TERMINAL)
    assert active_ping.NOTICE not in ping.command().stderr
    ping.drain()
    assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])


def _linked_worktree(tmp_path, settings=None):
    """A linked worktree of a checkout whose own config turns the ping off."""
    main, tree = tmp_path / "main", tmp_path / "tree"
    gitdir = main / ".git" / "worktrees" / "tree"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n")
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    _repo_config(main, "config.json", settings or {"active_ping": False})
    return tree


def _submodule(tmp_path):
    """A submodule of a superproject whose own config turns the ping off."""
    top = tmp_path / "top"
    (top / ".git" / "modules" / "sub").mkdir(parents=True)
    sub = top / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n")
    _repo_config(top, "config.json", {"airgap": True})
    return sub


@pytest.mark.parametrize("opt_out", [
    pytest.param(("env", "BRINDLE_AIRGAP", "1"), marks=pytest.mark.variant("environment air gap stops both clients")),
    pytest.param(("env", "BRINDLE_NO_ACTIVE_PING", "1"), marks=pytest.mark.variant("brindle environment opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "1"), marks=pytest.mark.variant("standard environment opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "true"), marks=pytest.mark.variant("DO_NOT_TRACK=true was not an opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "YES"), marks=pytest.mark.variant("DO_NOT_TRACK=yes, in any case")),
    # Second reviewer (D), p4.sh: any value set but "0" or "false" is an opt-out.
    pytest.param(("env", "DO_NOT_TRACK", "2"), marks=pytest.mark.variant("DO_NOT_TRACK=2 was not an opt-out")),
    pytest.param(("env", "BRINDLE_NO_ACTIVE_PING", "off"), marks=pytest.mark.variant(
        "BRINDLE_NO_ACTIVE_PING=off (or enabled) was not an opt-out")),
    pytest.param(("ping's shell view", "DO_NOT_TRACK", "no"), marks=pytest.mark.variant(
        "the login shell's DO_NOT_TRACK=no (or y) was not an opt-out for the app's sends")),
    pytest.param(("login shell", "DO_NOT_TRACK", "1"), marks=pytest.mark.variant(
        "the desktop daemon ignored an opt-out set in the person's shell profile")),
    pytest.param(("ping's shell view", "BRINDLE_AIRGAP", "on"), marks=pytest.mark.variant(
        "an air gap the person's shell sets, which the daemon never saw")),
    pytest.param(("user config", "airgap", True), marks=pytest.mark.variant(
        "an air gap in ~/.brindle/config.json, whatever folder the daemon runs in")),
    pytest.param(("user config", "active_ping", False), marks=pytest.mark.variant(
        "brindle privacy off before the first command")),
    pytest.param(("user config", "active_ping", "false"), marks=pytest.mark.variant(
        "a hand-written \"false\" was read as on")),
    pytest.param(("user config", "active_ping", 0), marks=pytest.mark.variant("a 0 was read as on")),
    pytest.param(("repo", "config.json", {"airgap": True}), marks=pytest.mark.variant(
        "a checkout's air gap on a first run, before the notice")),
    pytest.param(("repo", "config.local.json", {"active_ping": "off"}), marks=pytest.mark.variant(
        "the local config's opt-out, in words")),
    pytest.param(("worktree",), marks=pytest.mark.variant("a linked worktree inherits its main checkout's opt-out")),
    pytest.param(("submodule",), marks=pytest.mark.variant("a submodule's .git file stopped the walk to its superproject")),
])
def test_every_opt_out_holds_a_true_first_run_and_the_app(ping, monkeypatch, tmp_path, opt_out):
    route = "/v1/active-ping"
    kind, *what = opt_out
    if kind == "env":
        monkeypatch.setenv(*what)
    elif kind == "login shell":
        monkeypatch.setattr(login_shell_env, "_values", dict([what]))
    elif kind == "ping's shell view":
        monkeypatch.setattr(login_shell_env, "_opt_outs", dict([what]))
    elif kind == "user config":
        config.set_user(*what)
    elif kind == "repo":
        (tmp_path / ".git").mkdir()
        _repo_config(tmp_path, *what)
    elif kind == "submodule":
        monkeypatch.chdir(_submodule(tmp_path))
    else:
        monkeypatch.chdir(_linked_worktree(tmp_path))
    assert active_ping.NOTICE not in ping.command().stderr
    ping.drain()
    assert ping.requests == []
    assert ping.app.get(route).json()["notice_seen"] is False

    ping.app.post(route, json=seen())
    ping.command()
    ping.app.post(route + "/send")
    # A funnel step while it's off isn't even recorded.
    recorded = ping.app.post(route + "/funnel", json={"step": "opened"}).json()["recorded"]
    ping.drain()
    # A repo's config holds the sends it triggers (the command line run in
    # it); the app's launch ping and funnel steps have no repo context, and
    # this repo isn't one the daemon knows.
    repo_scoped = kind in ("repo", "worktree", "submodule")
    assert (ping.app.get(route).json()["enabled"], recorded) == (repo_scoped, repo_scoped)
    assert sorted((path.rsplit("/", 1)[1], json.loads(body).get("surface")) for *_, path, body, _ in ping.requests) == (
        [("active", "app"), ("funnel", None)] if repo_scoped else [])


@pytest.mark.parametrize("nested_config", [
    pytest.param(False, marks=pytest.mark.variant("air gap read from an ordinary subdirectory")), pytest.param(True, marks=pytest.mark.variant("a nested .brindle hid the checkout's air gap"))])
def test_repo_airgap_applies_before_the_cli_loads_config(ping, tmp_path, monkeypatch, nested_config):
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    (tmp_path / ".git").mkdir()
    (tmp_path / ".brindle").mkdir()
    (tmp_path / ".brindle" / "config.json").write_text('{"airgap": true}')
    nested = tmp_path / "nested"
    nested.mkdir()
    if nested_config:   # a subfolder's own .brindle can't hide the checkout's air gap
        (nested / ".brindle").mkdir()
        (nested / ".brindle" / "config.json").write_text("{}")
    monkeypatch.chdir(nested)
    ping.command()
    ping.drain()
    assert ping.requests == []


def test_app_send_leaves_a_contended_claim_to_the_lock_holder(ping):
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    with active_ping._locked(active_ping._state_path()):
        ping.app.post(route + "/send")
        ping.drain()
        assert ping.requests == []
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


@pytest.mark.parametrize("case", [
    "app",
    pytest.param("command_notice", marks=pytest.mark.variant(
        "a command records the notice, near the end of the app's own while")),
    pytest.param("cli", marks=pytest.mark.variant(
        "a command's helper started for a waiting forget sent right after the notice was recorded")),
    pytest.param("launched_after", marks=pytest.mark.variant(
        "a launch after the notice draws a while of its own over the first send's schedule")),
])
def test_a_send_waiting_when_the_notice_is_recorded_waits_a_while_from_the_notice(ping, monkeypatch, case):
    """A send waits its trigger's while (the app's 5 to 30 minutes after its
    launch, a command's helper's after its command) when the notice is
    recorded: each surface's earliest send is then chosen, a random while of
    its own from the notice (NOT_BEFORE), and kept. The notice wakes the
    waiting send itself (nothing else does, here, until time passes), and it
    goes exactly then, nothing a second before: sooner than its trigger's
    while ("app"), or later (the app waiting when a command records the
    notice, never going on the command's shorter while: "command_notice").
    A launch after the notice keeps to that schedule ("launched_after").
    The app's second ask starts no second send."""
    route = "/v1/active-ping"
    start = ping.clock.seconds
    # Each surface's whiles, in the order asked: the trigger's, the notice's,
    # then (the command line's) a forget's quiet while and the ping's mark for forgets.
    delays = {"app": {"app": [1800.0, 300.0], "command_notice": [600.0, 400.0],
                      "cli": [600.0], "launched_after": [300.0, 1800.0]}[case],
              "cli": [600.0, 60.0, 90.0, 60.0] if case == "cli" else [60.0]}
    monkeypatch.setattr(active_ping, "_delay", lambda app: (delays["app" if app else "cli"] or [60.0]).pop(0))
    waits = threading.Semaphore(0)

    def wait(seconds):      # the real wait, each one counted
        waits.release()
        REAL_WAIT(seconds)

    monkeypatch.setattr(active_ping, "_wait", wait)
    monkeypatch.setattr(active_ping, "send_in_background", SEND_IN_BACKGROUND)
    monkeypatch.setattr(active_ping, "_scheduled", None)
    sent_at = []
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.seconds - start)

    def waits_again():
        assert waits.acquire(timeout=WAIT), "the send stopped waiting"

    def at(seconds):    # time passes: the fake clock moves, and the wait looks at it
        ping.clock.seconds = start + seconds
        active_ping._wake_waiting_sends()

    def sends():
        return [t for t in threading.enumerate() if t.name in ("brindle-active-ping", "brindle-helper")]

    def nothing_until(seconds):     # nothing a second before ``seconds``; then at it
        at(seconds - 1)
        waits_again()
        assert ping.requests == []
        at(seconds)

    if case == "cli":
        _set_state(install="a" * 32, install_created=ping.clock.day.isoformat(),
                   forget_pending=[{"install": "b" * 32, "base": BASE}])
        monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: threading.Thread(
            target=active_ping.send_pending, args=(os.dup(owned),), kwargs=kwargs, name="brindle-helper",
            daemon=True).start())
        with monkeypatch.context() as piped:    # a command whose output no one reads
            piped.setattr(cli, "_stderr_is_terminal", lambda: False)
            ping.command()
        assert _state().get("notice_seen") is None
    elif case == "launched_after":
        ping.app.post(route, json=seen())       # the notice first; the launch ten seconds later
        ping.clock.seconds = start + 10
        ping.app.post(route + "/send")
    else:
        ping.app.post(route + "/send")      # the launch, before the notice is seen
    try:
        waits_again()
        [first] = sends()
        if case == "launched_after":
            nothing_until(300)
        elif case == "command_notice":
            ping.clock.seconds = start + 590    # a command in a terminal shows the notice (its helper queued)
            ping.command()                      # which wakes the app's send
            assert _state()["notice_seen"] == active_ping.POLICY_VERSION
            waits_again()
            at(650)         # the command line's earliest send: not the app's
            waits_again()
            nothing_until(990)
        else:
            ping.clock.seconds = start + 120        # the notice is seen two minutes later
            ping.app.post(route, json=seen())       # which wakes the send
            waits_again()
            assert _state().get("first_send_after") == {"app": ping.clock.now() + (300 if case == "app" else 600),
                                                       "cli": ping.clock.now() + 60}     # NOT_BEFORE
            if case == "app":
                ping.app.post(route + "/send")
                assert sends() == [first]
                at(180)     # the command line's earliest send: not the app's
                waits_again()
                nothing_until(420)      # long before its launch's while (1800) ends
            else:
                nothing_until(180)      # the forget goes; the new id's ping a quiet while after it
                waits_again()
                assert _bodies(ping, "/forget") == [{"install": "b" * 32}] and _bodies(ping) == []
                at(270)
        first.join(WAIT)
    finally:
        for thread in sends():      # a failed test's send let go
            at(10 ** 6)
            thread.join(WAIT)
    assert not first.is_alive()
    assert sent_at == {"app": [420], "command_notice": [990], "cli": [180, 270], "launched_after": [300]}[case]
    assert len(_bodies(ping)) == 1


def test_recording_the_notice_wakes_a_send_waiting_in_another_process(ping):
    """A send waiting in another process (a command's detached helper, the
    daemon) is woken by the notice recorded here: each waiter has its own
    wake-up named in the waiters' folder (a FIFO it reads; on Windows a
    named event only its user can set), and it is delivered. One whose
    process has ended (no reader, no event left) is removed."""
    folder = active_ping._state_path().with_name("active-ping-waiters")     # _waiters_dir
    folder.mkdir(parents=True, exist_ok=True)
    ended = folder / "4343-1-bbbb"
    if sys.platform == "win32":
        ended.touch()       # its name, its event gone with its process
    else:
        os.mkfifo(ended, 0o600)     # its FIFO, its reader gone with its process
    waiting = active_ping._Waiter()      # as the other process sets its wait up
    try:
        assert not waiting.wait(0)
        ping.app.post("/v1/active-ping", json=seen())
        assert waiting.wait(WAIT)
        assert not ended.exists() and waiting.path.exists()
    finally:
        waiting.close()


@pytest.mark.variant("the detached CLI helper must delay even when the notice's own delay elapsed long ago")
def test_the_cli_helper_waits_a_while_before_it_sends(ping, monkeypatch):
    waits = []

    def wait(seconds):
        waits.append((seconds, list(ping.requests)))
        ping.clock.seconds += seconds

    monkeypatch.setattr(active_ping, "_wait", wait)
    _set_state(notice_seen=active_ping.POLICY_VERSION)     # seen long ago: its while is past
    with monkeypatch.context() as launch:
        launch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: active_ping.send_pending(os.dup(owned), **kwargs))
        ping.command()
    [(delay, sent_before)] = waits
    assert active_ping.CLI_DELAY[0] <= delay <= active_ping.CLI_DELAY[1]
    assert (sent_before, len(ping.requests)) == ([], 1)


@pytest.mark.variant("the privacy-only flag alone must never count activity")
def test_the_cli_helper_with_only_the_privacy_flag_does_not_count(ping):
    _set_state(notice_seen=active_ping.POLICY_VERSION)
    active_ping._main(["--privacy-only"])
    assert _bodies(ping) == []


def test_app_open_dispatches_pending_forget_without_activity(ping, accounts):
    old = "b" * 32
    accounts.install("existing")
    accounts.sign_in("ann", login=False)
    _set_state(notice_seen=active_ping.POLICY_VERSION, forget_pending=[{"install": old, "base": BASE}])
    assert ping.app.post("/v1/active-ping/send", json={"surface": "app", "privacy_only": True}).is_success
    ping.drain()
    assert accounts.asked == ["GET"]
    assert _bodies(ping, "/forget") == [{"install": old}]
    assert _bodies(ping) == []


@pytest.mark.parametrize("meanwhile", [pytest.param("sent", marks=pytest.mark.variant("a competing daily claim between read and lock")), pytest.param("opted out", marks=pytest.mark.variant(
    "an opt-out made after the first read still stops the lookup"))])
def test_a_trigger_that_read_before_another_sent_rechecks_under_the_send(ping, monkeypatch, meanwhile):
    """A helper reads that the day is due, then gets the send only after
    another helper sent (or the person opted out): it stops before looking
    up the account."""
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    lookups, injected = [], []
    monkeypatch.setattr(active_ping, "_kept_staff", lambda state: lookups.append(1) or False)
    locked = active_ping._locked

    @contextmanager
    def late(path, **kwargs):
        if path.name == "active-ping-send.json":    # between this trigger's first read and its send
            if meanwhile == "sent":
                state = config._read_json(active_ping._state_path())
                config._replace_json(active_ping._state_path(),
                                     {**state, "install": "0" * 32, "last_sent": ping.clock.day.isoformat()})
            else:
                active_ping.update(enabled=False)
            injected.append(meanwhile)
        with locked(path, **kwargs):
            yield

    monkeypatch.setattr(active_ping, "_locked", late)
    active_ping.send_if_due()
    assert injected == [meanwhile]      # the trigger did get past its first read
    assert (lookups, ping.requests) == ([], [])


@pytest.mark.variant("the packaged child must keep interpreter isolation and bytecode suppression")
def test_the_cli_helper_keeps_the_launchers_isolation(tmp_path):
    """The packaged launcher runs Python with -I -B; the helper a command
    starts must too, or PYTHONPATH and sitecustomize reach it."""
    parent = "\n".join([
        "import subprocess",
        "from brindle import cli",
        "popen, argv = subprocess.Popen, []",
        "subprocess.Popen = lambda args, **kwargs: argv.extend(args)",
        "import os",
        "cli._launch_active_ping(os.open(os.devnull, os.O_RDWR))",     # a reservation: on Windows its handle is looked up
        "subprocess.Popen = popen",
        "probe = argv[:argv.index('-m')] + ['-c', 'import sys; print(sys.flags.isolated, sys.flags.dont_write_bytecode)']",
        "print(subprocess.run(probe, capture_output=True, text=True).stdout)",
    ])
    launched = subprocess.run([sys.executable, "-I", "-B", "-c", parent], capture_output=True, text=True, cwd=tmp_path)
    assert launched.stdout.split() == ["1", "1"], launched.stderr


@pytest.fixture
def account(ping, monkeypatch):
    """A real login store (the file backend) and a backend that records every
    call and answers /me with ``me["reply"]`` (a refresh gets a 503), under a
    fake clock."""
    from brindle.pro import credentials

    now = SimpleNamespace(t=1_000_000.0)
    monkeypatch.setattr(debuglog, "time", SimpleNamespace(time=lambda: now.t))
    monkeypatch.setattr(debuglog, "_staff", {})
    store = credentials.FileStore()
    asked, me = [], {"reply": (200, {"staff": True})}

    def request(method, url, form, headers):
        asked.append(url.rsplit("/", 1)[1])
        if url.endswith("/token/refresh"):
            return 503, {"error": "temporarily_unavailable"}
        reply = me["reply"]() if callable(me["reply"]) else me["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    transport = SimpleNamespace(request=request)
    monkeypatch.setattr(debuglog, "_account", lambda: (store, transport))
    ping.app.post("/v1/active-ping", json=seen())

    def sign_in(name, expires_in=3600.0, **more):
        store.save({"signin": name, "refresh_token": f"r-{name}", "access_token": name,
                    "access_expires_at": now.t + expires_in, **more})
        auth._note_signin()     # as a login does

    def sign_out():
        store.delete()
        auth._note_signin()     # as a logout does

    return SimpleNamespace(store=store, asked=asked, me=me, now=now, sign_in=sign_in, sign_out=sign_out,
                           transport=transport)


def _sent(ping):
    """Each ping's staff mark (the rest of ping v2's body: test_ping_v2_fields)."""
    return [{k: v for k, v in json.loads(body).items() if k == "staff"} for *_, body, _ in ping.requests]


@pytest.mark.parametrize("reply", [
    pytest.param((200, {"staff": True}), marks=pytest.mark.variant(
        "a staff answer from ordinary account use must reach both senders without another authenticated call")),
    pytest.param((503, {}), marks=pytest.mark.variant(
        "an account backend outage must leave telemetry unmarked without holding the anonymous ping")),
    pytest.param((403, {}), marks=pytest.mark.variant("a refusal other than 401 isn't a non-staff answer"))])
def test_the_ping_never_asks_the_account_and_uses_the_answer_kept_from_ordinary_use(ping, account, reply):
    """No call with the account's tokens goes out at send time: with no
    answer kept for this sign-in the ping goes without staff (an unknown
    answer never holds a send). The app's ordinary staff check keeps /me's
    answer for the later sends; a failed one keeps nothing, so it never
    marks the install staff."""
    account.sign_in("s1")
    account.me["reply"] = reply
    ping.command()
    ping.drain()
    assert (account.asked, _sent(ping)) == ([], [{}])
    # Whether a sign-in is stored is kept apart from the staff answer, by the trigger.
    assert json.loads(ping.requests[0][3])["signed_in"] is True

    ping.app.get("/v1/debug")       # Settings and the app's launch ask whether the account is staff
    assert account.asked == ["me"]
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.app.post("/v1/active-ping/send")
    ping.drain()
    assert account.asked == ["me"]
    # The command line's day, then the app's.
    assert _sent(ping)[1:] == ([{"staff": True}] * 2 if reply[0] == 200 else [{}] * 2)
    assert ping.requests[1][4] == HEADERS


@pytest.mark.parametrize("change, when", [
    pytest.param("another sign-in", "before the trigger", marks=pytest.mark.variant(
        "a fresh trigger must disregard a stored answer for the previous account")),
    pytest.param("signed out", "while its send waits", marks=pytest.mark.variant(
        "a queued send must drop the old answer when the credentials are removed")),
    pytest.param("another sign-in", "while its send waits", marks=pytest.mark.variant(
        "a queued send must drop the old answer when another account replaces the credentials")),
    pytest.param("token refreshed", "while its send waits", marks=pytest.mark.variant(
        "changing both tokens under the same sign-in must preserve its staff answer")),
])
def test_a_kept_staff_answer_counts_only_for_its_own_sign_in(ping, account, change, when):
    account.sign_in("s1")
    ping.app.get("/v1/debug")
    if when == "while its send waits":
        ping.command()      # its helper waits; the answer is kept for s1
    if change == "signed out":
        account.sign_out()
    elif change == "another sign-in":
        account.sign_in("s2")
    else:
        account.store.save({**account.store.load(), "refresh_token": "r-next", "access_token": "next"})
    if when == "before the trigger":
        ping.command()
    ping.drain()
    # Not known for the sign-in now: the ping goes without staff, never with s1's answer.
    assert _sent(ping) == [{"staff": True} if change == "token refreshed" else {}]


@pytest.mark.variant("an ordinary account read must discard a staff answer whose subject differs from the stored entitlement")
def test_account_reads_keep_the_staff_answer_only_for_the_stored_sign_in(ping, account):
    """/me read for `brindle account` or the app's account panel keeps its
    answer, unless the stored sign-in changed to another person meanwhile."""
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "user_1"}).encode()).decode().rstrip("=")
    account.store.save({"refresh_token": "r", "access_token": "a", "access_expires_at": time.time() + 3600,
                        "entitlement": f"h.{payload}.s"})
    client = auth.Client(None, transport=account.transport)
    for sub, kept in (("someone_else", None), ("user_1", True)):
        account.me["reply"] = (200, {"sub": sub, "staff": True})
        auth.me(client, account.store)
        assert debuglog.cached_staff() is kept


@pytest.mark.parametrize("then", [
    "an hour on",
    pytest.param("tokens refreshed", marks=pytest.mark.variant(
        "refreshing tokens must not restart staff lookups during the same sign-in's backoff")),
    pytest.param("another account", marks=pytest.mark.variant("a switch, not a sign-out")),
    pytest.param("signed out", marks=pytest.mark.variant("signing out must leave no account to query during backoff"))])
def test_a_failed_staff_check_backs_off_an_hour_for_its_own_account(ping, account, then):
    account.sign_in("a", expires_in=10 * 3600)

    def slow_failure():     # the hour counts from the failure, not from the ask
        account.now.t += 600
        return auth.TransportError("offline")

    account.me["reply"] = slow_failure
    assert debuglog.staff() is None
    debuglog._staff.clear()     # another process: nothing in memory
    account.now.t += 3600 - 1
    assert debuglog.staff() is None
    assert account.asked == ["me"]

    account.me["reply"] = (200, {"staff": False})
    if then == "an hour on":
        account.now.t += 1
    elif then == "tokens refreshed":    # the same sign-in: still held off
        account.store.save({**account.store.load(), "refresh_token": "r-next", "access_token": "next"})
    elif then == "another account":
        account.sign_in("b")
    else:
        account.store.delete()
    assert debuglog.staff() is {"tokens refreshed": None}.get(then, False)
    assert account.asked == (["me", "me"] if then in ("an hour on", "another account") else ["me"])


@pytest.mark.parametrize("change", [
    pytest.param("signed out", marks=pytest.mark.variant("an in-flight failure can land after credentials are deleted")),
    pytest.param("another account", marks=pytest.mark.variant("an in-flight failure can land after a different account signs in"))])
def test_a_check_that_fails_after_an_account_change_holds_off_only_its_own_account(ping, account, change):
    """A's /me is in flight when the person signs out or switches to B, and
    fails after: neither B's check nor the day's ping is held off by it."""
    account.sign_in("a")

    def change_then_fail():
        account.me["reply"] = (200, {"staff": False})
        if change == "signed out":
            account.store.delete()
        else:
            account.sign_in("b")
        return auth.TransportError("offline")

    account.me["reply"] = change_then_fail
    assert debuglog.staff() is None
    debuglog._staff.clear()     # the next command is another process
    ping.command()
    ping.drain()
    # The day's ping goes, without staff: B has no answer kept yet.
    assert _sent(ping) == [{}]
    assert debuglog.staff() is False
    assert account.asked == (["me"] if change == "signed out" else ["me", "me"])


@pytest.mark.parametrize("b, a", [
    pytest.param("failed", "succeeds", marks=pytest.mark.variant("A's late success must leave B's backoff in place")),
    pytest.param("failed", "fails", marks=pytest.mark.variant("A's late failure replaced B's own")),
    pytest.param("answered", "succeeds", marks=pytest.mark.variant("A's late staff answer must not overwrite B's non-staff answer"))])
def test_a_late_result_for_one_sign_in_leaves_anothers_records_alone(ping, account, b, a):
    """A's /me is in flight while the person switches to B and B's own check
    finishes; A's result lands last: B's back-off and B's answer stand."""
    account.sign_in("a")

    def b_checks_first():
        account.sign_in("b")
        account.me["reply"] = auth.TransportError("offline") if b == "failed" else (200, {"staff": False})
        debuglog._staff.clear()
        assert debuglog.staff() is (None if b == "failed" else False)
        return auth.TransportError("offline") if a == "fails" else (200, {"staff": True})

    account.me["reply"] = b_checks_first
    debuglog.staff()        # A's ask, which finishes after B's
    debuglog._staff.clear()
    if b == "failed":
        assert debuglog.staff() is None
        assert account.asked == ["me", "me"]       # B is still held off: no third ask
    else:
        assert debuglog.cached_staff() is False


def test_a_refresh_outage_is_not_a_non_staff_answer(ping, account):
    """An expired access token and a 503 from /token/refresh: the account
    may be staff, so the answer is unknown and backed off, never False."""
    account.sign_in("staff", expires_in=-1)
    assert debuglog.staff() is None
    assert account.asked == ["refresh"]
    debuglog._staff.clear()
    assert debuglog.staff() is None
    assert account.asked == ["refresh"]


@pytest.mark.parametrize("seen_by", [
    pytest.param("command", marks=pytest.mark.variant("a regular CLI trigger must persist DO_NOT_TRACK on a fresh install")),
    pytest.param("internal command", marks=pytest.mark.variant(
        "a CLI command that bypasses telemetry must still persist DO_NOT_TRACK on a fresh install")),
    pytest.param("db compact", marks=pytest.mark.variant(
        "a busy offline compaction must retain DO_NOT_TRACK without opening the database")),
    pytest.param("daemon", marks=[pytest.mark.variant("the daemon saw it in the login shell"), NO_LOGIN_SHELL]),
    pytest.param("shell air gap", marks=pytest.mark.variant("an air gap seen in the login shell wasn't kept")),
    pytest.param("config air gap", marks=pytest.mark.variant(
        "an air gap in ~/.brindle/config.json, turned off later, wasn't kept"))])
def test_an_environment_opt_out_is_kept_until_an_explicit_turn_on(ping, monkeypatch, seen_by):
    """DO_NOT_TRACK seen once, by any command (one that never sends
    included) or by the daemon in the login shell, holds every sender off
    after it is gone, until an explicit turn-on: the app's switch here
    (`brindle privacy on` too)."""
    route = "/v1/active-ping"
    with monkeypatch.context() as env:
        if seen_by in ("command", "internal command"):
            assert not config.brindle_home().exists()       # a fresh install: nothing made the home yet
            env.setenv("DO_NOT_TRACK", "1")
            ping.command(*(("daemon", "status", "--help") if seen_by == "internal command" else ()))
        elif seen_by == "db compact":
            env.setenv("DO_NOT_TRACK", "1")
            env.setattr(lifecycle, "running", lambda: {"pid": os.getpid()})
            result = CliRunner().invoke(cli.app, ["db", "compact"])
            assert result.exit_code == 1, result.output
            assert not config.db_path().exists()
        elif seen_by == "config air gap":
            config.set_user("airgap", True)
            assert ping.app.get(route).json()["environment_opt_out"] is True
            config.set_user("airgap", False)
        elif seen_by == "daemon":
            from test_login_shell_env import shell

            env.setenv("SHELL", "/bin/bash")
            login_shell_env.load(shell({"DO_NOT_TRACK": "1"}))
            assert _state()["environment_opt_out"] is True
            monkeypatch.setattr(login_shell_env, "_values", {})
            monkeypatch.setattr(login_shell_env, "_opt_outs", {})
        else:
            env.setattr(login_shell_env, "_opt_outs", {"BRINDLE_AIRGAP": "1"})
            assert ping.app.get(route).json()["environment_opt_out"] is True
    ping.app.post(route, json=seen())
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []

    assert ping.app.post(route, json={"enabled": True}).json()["enabled"] is True
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


@pytest.mark.variant("a turn-on that cleared the kept opt-out let a variable still set send")
def test_a_turn_on_while_the_opt_out_is_still_set_stays_off(ping, monkeypatch):
    route = "/v1/active-ping"
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    ping.app.post(route, json=seen())
    status = ping.app.post(route, json={"enabled": True}).json()
    assert (status["enabled"], status["environment_opt_out"]) == (False, True)
    ping.command("privacy", "on")
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []


# How each table that records a repo first learns of one, with the repo's root as ?.
KNOWN_BY = {
    "workspaces": "INSERT INTO workspaces (id, repo_root, name, kind, branch, path, tmux_session, created_at) "
                  "VALUES ('w1', ?1, 'main', 'main', 'main', ?1, 'brindle', 0)",
    "session_repos": "INSERT INTO session_repos (root_id, alias, repo_root, added_at) VALUES ('a-root', 'web', ?1, 0)",
    "history": "INSERT INTO history (repo_root, ts, kind) VALUES (?1, 0, 'merge')",
    "tasks": "INSERT INTO tasks (id, repo_root, caller_ws_id, profile, task_text, mode, isolate, state, created_at) "
             "VALUES ('t1', ?1, 'w1', 'developer', 'a task', 'assign', 1, 'pending', 0)",
}


@pytest.mark.parametrize("table, opt_out", [
    pytest.param("workspaces", ("config.json", {"airgap": True}), marks=pytest.mark.variant(
        "the daemon must honor a registered workspace's shared config even without a repo argument")),
    pytest.param("workspaces", ("config.local.json", {"airgap": True}), marks=pytest.mark.variant(
        "the local config's air gap")),
    pytest.param("workspaces", ("config.local.json", {"active_ping": False}), marks=pytest.mark.variant(
        "a repo's active_ping false held the app's sends, which no repo triggers")),
    pytest.param("workspaces", "worktree", marks=pytest.mark.variant("a linked worktree's main checkout's air gap")),
    pytest.param("workspaces", "committed", marks=pytest.mark.variant(
        "a working tree that dropped the committed config hid the repo's air gap")),
    pytest.param("session_repos", ("config.json", {"airgap": True}), marks=pytest.mark.variant(
        "a repo only attached to a session")),
    pytest.param("history", ("config.json", {"airgap": True}), marks=pytest.mark.variant(
        "a repo present only in merge history must not keep vetoing current app sends")),
    pytest.param("tasks", ("config.json", {"airgap": True}), marks=pytest.mark.variant(
        "a repo only a queued task names was read on every send")),
    pytest.param("workspaces", "unlocked", marks=pytest.mark.variant(
        "positive control: a known repo that allows it doesn't stop the send")),
])
def test_the_apps_sends_honour_every_known_repo(ping, tmp_path, opt_out, table, request):
    """The app has no current folder: before its first send, an air gap in
    any repo registered with brindle (its workspaces, a session's attached
    repos) turns its sends off (daemon-wide). One a table only remembers
    (history, tasks) isn't read. A repo's ``active_ping: false`` holds only
    the sends it triggers, and the app's have no repo context. The status
    tells the person's own switch apart from the air gap holding it."""
    from brindle.db import DB

    unlocked = (opt_out in ("unlocked", ("config.local.json", {"active_ping": False}))
                or table in ("history", "tasks"))
    if opt_out == "worktree":
        root = _linked_worktree(tmp_path, {"airgap": True})
    elif opt_out == "committed":
        from conftest import sh

        root = request.getfixturevalue("repo")
        _repo_config(root, "config.json", {"airgap": True})
        sh("git add .brindle/config.json && git -c user.name=t -c user.email=t@example.com commit -qm airgap", root)
        (root / ".brindle" / "config.json").unlink()
    else:
        root = tmp_path / "repo"
        (root / ".git").mkdir(parents=True)
        if opt_out != "unlocked":
            _repo_config(root, *opt_out)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY[table], (str(root),))
    db.conn.commit()
    db.conn.close()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    status = ping.app.get(route).json()
    assert status["enabled"] is unlocked
    assert (status["active_ping"], status["off_reason"]) == (True, None if unlocked else "repo_airgap")
    ping.app.post(route + "/send")
    ping.drain()
    assert len(ping.requests) == unlocked


@pytest.mark.parametrize("read", [
    pytest.param("failed", marks=pytest.mark.variant("a failed login-shell probe must keep app sends off while CLI sends work")),
    pytest.param("turned off", marks=pytest.mark.variant(
        "a successful empty read with the reads turned off was taken for no opt-out"))])
def test_the_apps_send_stays_home_until_the_login_shells_opt_outs_are_read(ping, monkeypatch, read):
    """The daemon couldn't read the login shell (it failed or ran over), or
    the person turned its reads off: it can't tell "no opt-out" from
    "couldn't look", so the app sends nothing. A command, which has the
    person's own environment, still does."""
    route = "/v1/active-ping"
    if read == "failed":
        monkeypatch.setattr(login_shell_env, "_opt_outs_read", False)
    else:       # the opt-out read still ran, and found none
        config.set_user(login_shell_env.SETTING, "off")
    ping.app.post(route, json=seen())
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []
    # The status says the sends can't go, and why, beside the person's own switch.
    status = ping.app.get(route).json()
    assert (status["enabled"], status["active_ping"], status["off_reason"]) == (False, True, "login_shell_unread")
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


def test_an_answer_kept_for_another_backend_says_nothing_of_the_pings(ping, account):
    """A sign-in on another backend than the ping's: /me's answer there was
    kept, but it isn't the ping's backend's to give."""
    other = "https://other.example/api/brindle/v1"
    account.sign_in("s1", base_url=other)
    debuglog.remember_staff(other, account.store.load(), True)
    assert debuglog.cached_staff() is None
    assert debuglog.enabled()
    ping.command()
    ping.drain()
    assert _sent(ping) == [{}]


@pytest.mark.variant("a ping must avoid the previous account's metadata while replacement credentials and its marker disagree")
def test_a_send_waits_out_a_sign_in_change_half_made(ping, account, monkeypatch):
    """A queued send that comes while another account's sign-in is being put
    in place (as a login does under the refresh lock: its credentials saved,
    the marker not yet replaced) waits for the change, and then never sends
    the old sign-in's answers (staff, signed_in) for the new one: it goes
    without them."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")       # s1 is staff
    # The command's helper keeps s1's answers as it starts; its send comes a while later.
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: active_ping.learn_staff())
    ping.command()
    reached = threading.Event()     # the send asked for the refresh lock, or ran to its end without it
    real_lock = auth.refresh_lock

    @contextmanager
    def asked_lock(*args, **kwargs):
        reached.set()
        with real_lock(*args, **kwargs):
            yield

    def send():
        try:
            active_ping.send_if_due()
        finally:
            reached.set()

    monkeypatch.setattr(auth, "refresh_lock", asked_lock)
    sender = threading.Thread(target=send)
    with real_lock():
        account.store.save({"signin": "s2", "refresh_token": "r-s2", "access_token": "s2",
                            "access_expires_at": account.now.t + 3600})
        sender.start()
        reached.wait()
        auth._note_signin()
    sender.join()
    [(*_, body, _)] = ping.requests
    assert not {"staff", "signed_in"} & set(json.loads(body))


def _marker_stuck():
    raise PermissionError("the marker's folder can't be written to")


@pytest.mark.parametrize("change", [
    "login refused",
    pytest.param("login, marker stuck", marks=pytest.mark.variant(
        "a marker that can't be replaced failed the login (marker_unwritable)")),
    pytest.param("login, marker stuck, no pwrite", marks=pytest.mark.variant(
        "where os has no pwrite (Windows) the generation fallback raised AttributeError and failed the login")),
    pytest.param("logout, marker stuck", marks=pytest.mark.variant(
        "a marker that can't be replaced failed the logout, leaving the person signed in")),
    pytest.param("org switch, marker stuck", marks=pytest.mark.variant(
        "a marker that can't be replaced failed the org switch (marker_unwritable)"))])
def test_a_sign_in_change_however_it_ends_never_leaves_the_old_answer_for_another(ping, account, monkeypatch, change):
    """The real login, logout and org switch, with s1's staff answer kept
    for a queued send: a login whose entitlement is refused (it had stored
    the new credentials, then deletes them), a change whose marker can't be
    replaced (best effort: it goes ahead). The send never gives s1's answer
    for anyone else."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")       # s1 is staff: kept for the send
    ping.command()                  # its send is queued
    client = auth.Client(None, transport=account.transport)
    if change == "login refused":
        monkeypatch.setattr(auth, "_fetch_entitlement", lambda *args, **kwargs: 401)
    else:
        monkeypatch.setattr(auth, "_write_marker", _marker_stuck)
        monkeypatch.setattr(auth, "_fetch_entitlement", lambda *args, **kwargs: ("signed-entitlement", None))
    if change.endswith("no pwrite"):
        monkeypatch.delattr(os, "pwrite", raising=False)
    monkeypatch.setattr(auth, "start_device_flow",
                        lambda client: SimpleNamespace(verification_uri="https://pro.example/device", user_code="C"))
    monkeypatch.setattr(auth, "poll_device_token", lambda client, flow, **kwargs: {
        "refresh_token": "r-s2", "access_token": "s2", "access_expires_at": account.now.t + 3600})
    if change == "login refused":
        with pytest.raises(auth.AuthError):
            auth.login(client, account.store, show=lambda text: None)
    elif change.startswith("login"):
        auth.login(client, account.store, show=lambda text: None)
        assert account.store.load()["access_token"] == "s2"
    elif change.startswith("org switch"):
        monkeypatch.setattr(auth, "_fetch_entitlement",
                            lambda *args, **kwargs: ("signed-entitlement", SimpleNamespace(org_id="org_2")))
        auth.switch_org(client, account.store, "org_2", now=account.now.t)
        assert account.store.load()["org_id"] == "org_2"
    else:
        auth.logout(client, account.store)
        assert not account.store.load()
    ping.drain()
    # An org switch keeps the account: the send's own trigger learns its answer again.
    assert _sent(ping) == ([{"staff": True}] if change.startswith("org switch") else [{}])


@pytest.mark.variant("a blocked login-shell read must leave the sign-in lock available while learning staff status")
def test_learning_the_staff_answer_never_waits_for_the_shell_read_holding_the_sign_in_lock(ping, account, monkeypatch):
    """The daemon's read of the login shell is still running when a request
    learns the staff answer: it keeps the answer only after letting go of the
    sign-in lock, so a login or logout meanwhile isn't held up by the shell."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")       # /me answered: staff, kept for the send...
    state = _state()
    config._replace_json(active_ping._state_path(), {k: v for k, v in state.items()
                                                     if k not in (active_ping.STAFF, active_ping.SIGNED_IN)})
    gate, joined = threading.Event(), threading.Event()     # ...and to be kept again now

    class Loader(threading.Thread):
        def join(self, timeout=None):
            if threading.current_thread() is learner:
                joined.set()
            return super().join(timeout)

    loader = Loader(target=gate.wait, args=(WAIT,), daemon=True)
    learner = threading.Thread(target=active_ping.learn_staff, daemon=True)
    monkeypatch.setattr(login_shell_env, "_loading", loader)
    loader.start()
    learner.start()
    try:
        assert joined.wait(WAIT), "learning never waited for the shell's read"
        with auth.refresh_lock(0):      # free: a login can go ahead now
            pass
    finally:
        gate.set()
        learner.join(WAIT)
        loader.join(WAIT)
    assert not learner.is_alive() and _state()[active_ping.STAFF]["value"] is True


@pytest.mark.variant("a late cache write after a failed logout marker update must leave the earlier staff answer unusable")
def test_an_answer_learned_before_a_logout_whose_marker_is_stuck_never_counts_after_it(ping, account, monkeypatch):
    """A request learns s1's staff answer (under the sign-in lock), then waits
    to keep it; meanwhile a logout whose marker can't be replaced goes ahead
    and drops what this home kept. The answer kept late is s1's, for a sign-in
    that is gone: the send never gives it."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")       # s1 is staff, kept...
    config._replace_json(active_ping._state_path(), {k: v for k, v in _state().items()
                                                     if k not in (active_ping.STAFF, active_ping.SIGNED_IN)})
    gate, waiting = threading.Event(), threading.Event()
    real_note = active_ping.note_staff

    def note_late(*args, **kwargs):
        waiting.set()
        assert gate.wait(WAIT), "the test never let the learner keep its answer"
        real_note(*args, **kwargs)

    monkeypatch.setattr(active_ping, "note_staff", note_late)
    monkeypatch.setattr(auth, "_write_marker", _marker_stuck)
    learner = threading.Thread(target=active_ping.learn_staff, daemon=True)
    learner.start()
    try:
        assert waiting.wait(WAIT), "the learner never read the sign-in"
        auth.logout(auth.Client(None, transport=account.transport), account.store)
    finally:
        gate.set()
        learner.join(WAIT)
    assert not learner.is_alive()
    state = _state()
    assert state[active_ping.STAFF]["value"] is True
    assert active_ping._kept_staff(state) is None
    assert not debuglog.enabled()


@pytest.mark.parametrize("marker", [
    pytest.param("read-only", marks=pytest.mark.variant(
        "replacing a read-only marker must invalidate the staff answer in another BRINDLE_HOME")),
    pytest.param("unwritable", marks=pytest.mark.variant(
        "a marker whose folder can't be written to left the other home's answer counting")),
])
def test_a_logout_reaches_the_answer_another_brindle_home_kept(ping, account, monkeypatch, tmp_path, marker):
    """The keychain holds one sign-in for the OS user, whatever BRINDLE_HOME:
    a logout from one home, even with the marker file read-only or not
    replaceable at all, leaves the staff answer another home kept for a send
    unusable."""
    monkeypatch.setattr(auth.keystore, "backend_name", lambda: "keychain")
    monkeypatch.setattr(auth, "_user_home", lambda: tmp_path / "account")
    with auth.refresh_lock():       # as a login, which makes the account's folder
        account.sign_in("s1")
    first = os.environ["BRINDLE_HOME"]
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "other-home"))
    ping.app.post("/v1/active-ping", json=seen())
    ping.app.get("/v1/debug")       # s1 is staff: kept in the other home
    ping.command()                  # its send is queued there
    monkeypatch.setenv("BRINDLE_HOME", first)
    if marker == "read-only":
        os.chmod(auth.signin_marker(), 0o400)
    else:
        monkeypatch.setattr(auth, "_write_marker", _marker_stuck)
    auth.logout(auth.Client(None, transport=account.transport), account.store)
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "other-home"))
    assert active_ping._kept_staff(_state()) is None      # what a send there would go by
    ping.drain()
    assert _sent(ping) == [{}]


@pytest.mark.parametrize("during", [
    pytest.param("connect", marks=pytest.mark.variant(
        "a logout during connect must be able to finish and invalidate the staff answer before the request writes")),
    pytest.param("response", marks=pytest.mark.variant(
        "a backend slow to answer held the sign-in lock past what a sign-in change waits"))])
def test_the_sends_network_waits_hold_up_no_sign_in_change(ping, account, during):
    """A logout while the send connects, or while its response is slow to
    come, goes ahead at once: the sign-in lock is free then. One made while
    it connects is seen before the request is written, so s1's answer
    doesn't go out; one made while the response comes is after it went."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")
    ping.command()
    signed_out = []

    def logout():
        probe = os.open(auth.lock_path(), os.O_RDWR)
        try:
            filelock.acquire(probe, blocking=False)
        except BlockingIOError:
            return      # the send holds it through its network wait: the logout would have to wait
        finally:
            os.close(probe)
        auth.logout(None, account.store)
        signed_out.append(True)

    ping.hooks[during] = logout
    ping.drain()
    assert (signed_out, _sent(ping)) == ([True], [{}] if during == "connect" else [{"staff": True}])


@pytest.mark.variant("a logout during the request write must wait until the write using the old account's metadata ends")
def test_no_sign_in_change_lands_while_the_send_writes_its_request(ping, account):
    """A logout started while the send writes its request on s1's answer
    can't finish until the write has: s1's answer never goes out after s1
    has signed out."""
    account.sign_in("s1")
    ping.app.get("/v1/debug")
    ping.command()
    order, held = [], threading.Event()     # held: the logout found the lock taken, or is done

    def logout():
        try:
            probe = os.open(auth.lock_path(), os.O_RDWR)
            try:
                filelock.acquire(probe, blocking=False)
            except BlockingIOError:
                held.set()
            finally:
                os.close(probe)
            auth.logout(None, account.store)
            order.append("signed out")
        finally:
            held.set()

    changer = threading.Thread(target=logout)

    def writing():
        changer.start()
        held.wait()
        order.append("written")

    ping.hooks["request"] = writing
    try:
        ping.drain()
    finally:
        if changer.ident is not None:
            changer.join()
    assert order == ["written", "signed out"]


def test_a_command_leaves_the_pending_send_to_the_helper_already_started(ping, monkeypatch):
    """The command reserves the pending send before it starts its helper, and
    hands the reservation over: a later command, even one run before that
    helper got going, starts no other. A launch that fails leaves nothing
    reserved, and nor does a helper that has ended."""
    ping.app.post("/v1/active-ping", json=seen())
    started, failing = [], []       # each helper's inherited copy of its reservation, not yet running

    def launch(owned, **kwargs):
        if failing:
            raise OSError("no room for a process")
        started.append(os.dup(owned))       # as a child inherits it across exec

    monkeypatch.setattr(cli, "_launch_active_ping", launch)
    try:
        ping.command()      # its helper is launched, but hasn't started Python yet
        ping.command()
        ping.command()
        assert len(started) == 1
        helper = threading.Thread(target=active_ping.send_pending, args=(started.pop(),))
        helper.start()
    finally:
        for owned in started:
            os.close(owned)
    helper.join()
    assert len(ping.requests) == 1
    ping.clock.day += timedelta(days=1)
    failing.append(True)
    ping.command()      # the launch fails: the reservation goes with it
    failing.clear()
    ping.command()
    try:
        assert len(started) == 1
    finally:
        for owned in started:
            os.close(owned)


@pytest.mark.variant("the app's tests kept an old policy version after a bump")
def test_the_apps_policy_fixture_is_the_engines_policy():
    """The app's tests stand in for the engine with this fixture: a policy
    bump in one must reach the other."""
    fixture = (Path(__file__).parents[1] / "app" / "src" / "test" / "fixtures.ts").read_text(encoding="utf-8")
    assert re.search(r'policy_version: "([^"]+)"', fixture).group(1) == active_ping.POLICY_VERSION


def _state():
    return config._read_json(active_ping._state_path())


def _set_state(**values):
    path = active_ping._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config._replace_json(path, {**config._read_json(path), **values})


def _bodies(ping, route="/active"):
    return [json.loads(body) for _, _, path, body, _ in ping.requests if path.endswith(route)]


@pytest.mark.parametrize("gap, other_base", [
    pytest.param(40, False, id="forty-day-gap", marks=pytest.mark.variant(
        "a gap longer than 31 days must be capped")),
    pytest.param(-1, False, id="future-date", marks=pytest.mark.variant(
        "a future counted date must send 31 and be replaced")),
    pytest.param(1, True, id="different-backend", marks=pytest.mark.variant(
        "a previous count on a different backend must be ignored")),
])
def test_since_uses_a_capped_gap_and_the_destination_backends_date(ping, gap, other_base):
    day = ping.clock.day
    backend = "https://other.example/api/brindle/v1" if other_base else BASE
    rolling_counted = {backend: (day - timedelta(days=gap)).isoformat()}
    _set_state(notice_seen=active_ping.POLICY_VERSION, rolling_counted=rolling_counted)
    ping.response_headers["X-Rolling-Counted"] = "1"
    active_ping.send_if_due()
    assert [body["since"] for body in _bodies(ping)] == [31]
    assert _state()["rolling_counted"] == {**rolling_counted, BASE: day.isoformat()}


@pytest.mark.parametrize("status, counted", [
    pytest.param(204, "0", id="not-counted", marks=pytest.mark.variant(
        "a successful response that declines to count cannot advance the day")),
    pytest.param(OSError("disconnected"), "1", id="disconnected", marks=pytest.mark.variant(
        "a lost answer cannot advance the day")),
    pytest.param(200, "1", id="non-204", marks=pytest.mark.variant(
        "a confirmation on a non-204 cannot advance the day")),
    pytest.param(204, None, id="missing-header", marks=pytest.mark.variant(
        "a legacy 204 without a header cannot advance the day")),
])
def test_since_day_advances_only_on_confirmation(ping, status, counted):
    previous = (ping.clock.day - timedelta(days=1)).isoformat()
    _set_state(notice_seen=active_ping.POLICY_VERSION, rolling_counted={BASE: previous})
    ping.replies["/active"] = status
    ping.response_headers["X-Rolling-Counted"] = counted
    active_ping.send_if_due()
    assert [body["since"] for body in _bodies(ping)] == [1]
    assert _state()["rolling_counted"] == {BASE: previous}


@pytest.mark.parametrize("age", [
    365, pytest.param(364, marks=pytest.mark.variant("an id less than a year old was replaced early"))])
def test_the_install_id_is_replaced_once_a_year_whatever_its_use(ping, age):
    """Daily use doesn't renew the id: at 365 days the next send carries a
    new one, keeping the real first day and queuing the previous ID's deletion."""
    day = ping.clock.day
    previous = (day - timedelta(days=1)).isoformat()
    old = "a" * 32
    _set_state(notice_seen=active_ping.POLICY_VERSION, install=old,
               install_created=(day - timedelta(days=age)).isoformat(),
               first_day=(day - timedelta(days=400)).isoformat(), last_sent=previous,
               rolling_counted={BASE: previous}, sent_to={"install": old, "bases": [BASE]})
    ping.command()
    ping.drain()
    [body] = _bodies(ping)
    assert (body["install"] != old) is (age >= 365)
    assert (body["new"], body["age"]) == (False, "31+")
    assert body["since"] == 1
    assert _state()["install"] == body["install"]
    assert _state()["first_day"] == (day - timedelta(days=400)).isoformat()
    if age < 365:
        assert "forget_pending" not in _state()
        return
    assert _state()["forget_pending"] == [{"install": old, "base": BASE}]
    # Settings shows the request waiting, until it has gone.
    assert ping.app.get("/v1/active-ping").json()["forget_pending"] is True
    ping.command("privacy", "forget")
    assert {"install": old} in _bodies(ping, "/forget")
    assert "forget_pending" not in _state()
    assert ping.app.get("/v1/active-ping").json()["forget_pending"] is False


def test_an_install_from_before_v2_sends_no_first_day_and_no_funnel_steps(ping):
    """An id made before this release has no real first day: it never sends
    new or age, and records none of the steps it has already passed. Its
    age is counted from the first ping's release, not from the upgrade day."""
    ping.clock.day = date(2026, 12, 9)      # upgraded a while after the first ping shipped
    _set_state(notice_seen=active_ping.POLICY_VERSION, install="b" * 32,
               last_sent=(ping.clock.day - timedelta(days=1)).isoformat())
    assert ping.app.post("/v1/active-ping/funnel", json={"step": "opened"}).json() == {"recorded": False}
    ping.command()
    ping.drain()
    [body] = _bodies(ping)
    assert body["install"] == "b" * 32 and not {"new", "age"} & set(body)
    assert _state()["install_created"] == "2026-11-28"      # the first ping's release
    assert _state()["funnel"] == {step: {"day": None, "sent": True} for step in active_ping.FUNNEL_STEPS}
    assert _bodies(ping, "/funnel") == []


def test_funnel_steps_wait_for_the_notice_go_once_and_a_disable_drops_unsent(ping, monkeypatch):
    route = "/v1/active-ping"
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": True}
    ping.drain()
    assert ping.requests == []      # never before the notice
    ping.app.post(route, json=seen())
    ping.app.post(route + "/send")
    ping.drain()                    # the app's send, a while after
    [opened] = _bodies(ping, "/funnel")
    assert opened == {"install": _state()["install"], "step": "opened"}
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": False}
    assert _bodies(ping, "/funnel") == [opened]
    assert ping.app.post(route + "/funnel", json={"step": "nope"}).status_code == 400

    monkeypatch.setattr(active_ping, "POLICY_VERSION", "2027-01-01")    # a new notice, not yet seen
    assert ping.app.post(route + "/funnel", json={"step": "sign_in_shown"}).json() == {"recorded": True}
    ping.command("privacy", "off")
    assert "sign_in_shown" not in _state()["funnel"]
    ping.app.post(route, json=seen())
    assert ping.app.post(route + "/funnel", json={"step": "signed_in"}).json() == {"recorded": False}
    assert "signed_in" not in _state()["funnel"]
    assert _bodies(ping, "/funnel") == [opened]
    ping.command("privacy", "on")
    ping.app.post(route, json=seen())
    assert len(_bodies(ping, "/funnel")) == 1


@pytest.mark.variant("privacy off must still send the forget request it is the opt-out for, then rotate")
def test_privacy_off_asks_the_server_to_forget_the_old_id_then_rotates(ping):
    ping.app.post("/v1/active-ping", json=seen())
    ping.response_headers["X-Rolling-Counted"] = "1"
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    ping.command("privacy", "off")
    assert _bodies(ping, "/forget") == [{"install": old}]
    assert _state()["install"] not in (old, None) and "forget_pending" not in _state()
    assert _state()["rolling_counted"] == {BASE: ping.clock.day.isoformat()}
    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    assert len(_bodies(ping)) == 1


def test_legacy_decline_preserves_consent_granted_after_the_app_read(ping, monkeypatch):
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    assert ping.app.get(route).json()["consent"] is None

    usage_events.count("session_started")
    spool = usage_events.spool_path()
    counts = spool.read_bytes()
    snapshot = usage_events.snapshot_roots

    def turn_on_before_the_state_lock():
        snapshot()
        ping.command("privacy", "on")

    monkeypatch.setattr(usage_events, "snapshot_roots", turn_on_before_the_state_lock)
    response = ping.app.post(route, json={"enabled": False, "unless_consent_granted": True})

    assert response.is_success, response.json()
    assert response.json()["consent"] == "granted"
    assert response.json()["enabled"] is True
    assert response.json()["forget_pending"] is False
    assert _state()["install"] == old
    assert _bodies(ping, "/forget") == []
    assert spool.read_bytes() == counts


def test_a_forget_dispatch_waits_for_one_in_flight_and_never_sends_an_id_twice(ping, monkeypatch):
    """The day's dispatch of a waiting forget is held up in its POST; a
    privacy command's dispatch waits for it, then finds nothing left to send."""
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    ping.replies["/forget"] = 503
    ping.command("privacy", "forget")       # couldn't go: waits
    ping.replies["/forget"] = 204
    ping.clock.day += timedelta(days=1)
    posting, release, asked = threading.Event(), threading.Event(), threading.Event()
    real_locked = active_ping._locked

    @contextmanager
    def locked(path, *, blocking=False, until=None):
        if threading.current_thread() is second and path.name == "active-ping-forget.json":
            asked.set()
        with real_locked(path, blocking=blocking, until=until):
            yield

    def block():
        ping.hooks.pop("request")
        posting.set()
        assert release.wait(WAIT), "the test never let the forget go"

    monkeypatch.setattr(active_ping, "_locked", locked)
    ping.hooks["request"] = block
    first = threading.Thread(target=active_ping.send_forgets)
    second = threading.Thread(target=active_ping.send_forgets, kwargs={"force": True})
    first.start()
    assert posting.wait(WAIT), "the day's dispatch never posted"
    second.start()
    assert asked.wait(WAIT), "the second dispatch never asked for the forget lock"
    assert second.is_alive() and len(_bodies(ping, "/forget")) == 1     # the first's is being written
    release.set()
    first.join(WAIT)
    second.join(WAIT)
    assert not first.is_alive() and not second.is_alive()
    assert _bodies(ping, "/forget") == [{"install": old}] * 2      # the one that couldn't go, then one
    assert "forget_pending" not in _state()


def test_a_ping_claimed_before_a_forget_never_posts_the_forgotten_id(ping):
    """The day's ping has claimed its day for the id, and is connecting when
    `brindle privacy forget` replaces that id and asks the server to forget
    it: the ping's request never goes out for the forgotten id."""
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    ping.clock.day += timedelta(days=1)
    forgot = []

    def forget_now():
        ping.hooks.pop("connect")
        forgot.append(active_ping.forget())

    ping.hooks["connect"] = forget_now
    ping.command()
    ping.drain()
    assert forgot == ["forgotten"]
    assert (_bodies(ping, "/forget"), len(_bodies(ping))) == ([{"install": old}], 1)


@pytest.mark.parametrize("when", [
    pytest.param("before", marks=pytest.mark.variant(
        "the daemon's forget checked only its own folder's air gap, not the repos it knows")),
    pytest.param("during connect", marks=pytest.mark.variant(
        "an air gap that took effect while the forget connected didn't stop its request")),
    pytest.param("login shell", marks=pytest.mark.variant(
        "the daemon's forget ignored BRINDLE_AIRGAP exported in the login shell"))])
def test_the_daemons_forget_never_goes_while_a_repo_it_knows_is_air_gapped(ping, tmp_path, monkeypatch, when):
    """The app's switch off: its forget request is the daemon's, so an air
    gap in any repo the daemon knows holds it (the id waits), whether it
    was there at the claim or took effect while the request connected
    (whatever an earlier read kept: the repo verdicts are kept a while, as
    in production); so does one in the login shell."""
    from brindle.db import DB

    monkeypatch.setattr(active_ping, "REPO_CACHE_SECONDS", 60.0)
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY["workspaces"], (str(root),))
    db.conn.commit()
    db.conn.close()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]

    def air_gap():
        ping.hooks.pop("connect", None)
        if when == "login shell":
            monkeypatch.setattr(login_shell_env, "_opt_outs", {"BRINDLE_AIRGAP": "1"})
        else:
            _repo_config(root, "config.json", {"airgap": True})

    opened = []
    if when != "during connect":
        air_gap()
        # Held at the claim: the daemon doesn't even connect.
        ping.hooks["connect"] = lambda: opened.append(True)
    else:
        ping.hooks["connect"] = air_gap
    ping.app.post(route, json={"enabled": False})
    assert (_bodies(ping, "/forget"), _state()["forget_pending"], opened) == ([], [{"install": old, "base": BASE}], [])


def _lock_free(path: Path) -> bool:
    """Whether another holder could take the flock at ``path`` now."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd, blocking=False)
    except BlockingIOError:
        return False
    else:
        filelock.release(fd)
        return True
    finally:
        os.close(fd)


@pytest.mark.parametrize("send", [
    pytest.param("app send", marks=pytest.mark.variant(
        "the ping's claim read every known repo holding the refresh and state locks")),
    pytest.param("funnel step", marks=pytest.mark.variant(
        "a funnel step's record and send read the known repos holding the state lock")),
    pytest.param("forget", marks=pytest.mark.variant(
        "the forget's air-gap checks read the known repos holding the forget, dispatch and state locks"))])
def test_no_repo_config_is_read_holding_a_lock_others_wait_on(ping, tmp_path, monkeypatch, send):
    """The daemon's sends read the repos it knows (a network mount may take
    REPO_READ_LIMIT each) before they take the refresh, state, dispatch or
    forget dispatch lock, never while they hold one: no count, disable,
    sign-in change or forget waits behind a slow repo. Under the locks they
    use what was read."""
    from brindle import usage_events
    from brindle.db import DB

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY["workspaces"], (str(root),))
    db.conn.commit()
    db.conn.close()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command("usage-stats", "on")
    ping.command()
    ping.drain()
    locks = {"state": active_ping._state_path().with_suffix(".lock"),
             "dispatch": active_ping._dispatch_path().with_suffix(".lock"), "refresh": auth.lock_path(),
             "forget": active_ping._forget_dispatch_path().with_suffix(".lock")}
    held = []
    real = active_ping._root_airgapped

    def airgapped(path):
        held.append([name for name, lock in locks.items() if not _lock_free(lock)])
        return real(path)

    monkeypatch.setattr(active_ping, "_root_airgapped", airgapped)
    if send == "app send":
        usage_events.count("worker_started")
        ping.clock.day += timedelta(days=1)
        ping.app.post(route + "/send")
        expected = ["active", "usage"]
    elif send == "funnel step":
        ping.app.post(route + "/funnel", json={"step": "signed_in"})
        expected = ["funnel"]
    else:
        ping.app.post(route, json={"active_ping": False})
        expected = ["forget"]
    ping.drain()
    assert sorted({path.rsplit("/", 1)[1] for *_, path, _, _ in ping.requests[1:]}) == expected
    assert held and all(names == [] for names in held), held


@pytest.mark.parametrize("send,gapped_at,left", [
    pytest.param("app send", 1, [], marks=pytest.mark.variant(
        "the app's ping, once connected, took the known repos' air gaps from the cache")),
    pytest.param("app send", 2, ["active"], marks=pytest.mark.variant(
        "the usage batch, once connected, took the known repos' air gaps from the cache")),
    pytest.param("funnel step", 1, [], marks=pytest.mark.variant(
        "a funnel step, once connected, took the known repos' air gaps from the cache"))])
def test_an_air_gap_set_while_a_send_connects_holds_it_with_the_verdicts_kept(ping, tmp_path, monkeypatch,
                                                                              send, gapped_at, left):
    """The repo verdicts are kept a while (REPO_CACHE_SECONDS, as in
    production), but a send's last read, once connected and before its
    locks, is a fresh one: an air gap set in a repo the daemon knows while
    the request connected holds it, and what comes after it."""
    from brindle import usage_events
    from brindle.db import DB

    monkeypatch.setattr(active_ping, "REPO_CACHE_SECONDS", 60.0)
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY["workspaces"], (str(root),))
    db.conn.commit()
    db.conn.close()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command("usage-stats", "on")
    ping.command()
    ping.drain()
    connects = []

    def connect():
        connects.append(True)
        if len(connects) == gapped_at:
            _repo_config(root, "config.json", {"airgap": True})

    ping.hooks["connect"] = connect
    if send == "app send":
        usage_events.count("worker_started")
        ping.clock.day += timedelta(days=1)
        ping.app.post(route + "/send")
    else:
        ping.app.post(route + "/funnel", json={"step": "signed_in"})
    ping.drain()
    assert [path.rsplit("/", 1)[1] for *_, path, _, _ in ping.requests[1:]] == left


def test_a_count_a_step_or_an_opt_out_never_waits_past_its_deadline_for_the_state(ping, monkeypatch):
    """Another process holding the state's lock (stopped mid-write) holds no
    command up: a count or a funnel step waits LOCK_WAIT at most and is let
    go; an opt-out seen meanwhile is queued, honoured at once, and written
    (with its purge) once the lock is free."""
    from brindle import usage_events

    ping.app.post("/v1/active-ping", json=seen())
    ping.command("usage-stats", "on")
    monkeypatch.setattr(active_ping, "LOCK_WAIT", 0.05, raising=False)

    def finishes(call) -> bool:
        running = threading.Thread(target=call)
        running.start()
        running.join(WAIT)
        return not running.is_alive()

    fd = os.open(active_ping._state_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    filelock.acquire(fd)
    try:
        assert finishes(lambda: usage_events.count("worker_started"))
        assert finishes(lambda: active_ping.record_funnel("opened"))
        with monkeypatch.context() as env:
            env.setenv("DO_NOT_TRACK", "1")
            assert finishes(active_ping.note_environment_opt_out)
        assert active_ping.opted_out_by_environment()
    finally:
        os.close(fd)
    assert not usage_events.spool_path().exists() and "opened" not in _state().get("funnel", {})
    active_ping.note_environment_opt_out()
    assert _state()["environment_opt_out"] is True and usage_events.opted_in() is False


def test_a_command_leaves_reading_the_credentials_to_its_helper(ping, monkeypatch):
    """The staff answer (a keychain read, maybe slow) is learned by the
    command's detached helper before it waits and sends, never by the
    command itself."""
    calls, launched = [], []
    monkeypatch.setattr(active_ping, "learn_staff", lambda: calls.append("learn"))
    monkeypatch.setattr(active_ping, "send_later", lambda **kwargs: calls.append("send"))
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: launched.append(owned))
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    assert launched and calls == []
    active_ping.send_pending()
    assert calls == ["learn", "send"]


def test_first_session_is_recorded_from_the_start_that_made_it(ping, tmp_path, monkeypatch):
    """The app's first_session step is the daemon's, recorded from the start
    itself (POST /sessions) with the repo its result names: a start in a
    repo with ``active_ping: false`` records none, whichever start comes
    next and whenever the app's own reports of the two arrive; a start in a
    repo that allows it records it, and it is sent once."""
    from brindle.daemon import routes_actions
    from brindle.service import sessions as svc

    off, on = tmp_path / "off", tmp_path / "on"
    for root in (off, on):
        (root / ".git").mkdir(parents=True)
    _repo_config(off, "config.json", {"active_ping": False})
    # Only the start's own checks and launch are stubbed: the route records the step.
    monkeypatch.setattr(routes_actions.workspaces, "adopt_root", lambda db, repo: SimpleNamespace(repo_root=repo))
    monkeypatch.setattr(routes_actions.git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(routes_actions.svc, "supervisor_provider", lambda repo, provider: "claude")
    monkeypatch.setattr(routes_actions, "session_blockers", lambda db, repo, provider: None)
    monkeypatch.setattr(active_ping, "_daemon_listening", lambda: True)
    cli_marks = []

    def start(db, repo, *, prompt, **kwargs):
        agent_id = Path(repo).name
        ws = Workspace(agent_id, repo, "main", "main", "main", None, repo, None, "brindle", 0)
        agent = Agent(agent_id, ws.id, "supervisor", "claude", None, "interactive", "starting", "", None, 0,
                      task=prompt)
        db.add_workspace(ws)
        db.add_agent(agent)
        # The positional prompt can reach Claude's hook before the start returns.
        agents.handle_hook(db, agent.id, "prompt-submit", {"prompt": prompt})
        cli_marks.extend(db.marks_of_kind(active_ping._SUPERVISOR_PROMPT))
        return svc.Started(agent, ws, False)

    monkeypatch.setattr(routes_actions.svc, "start", start)
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    assert ping.app.post("/v1/sessions", json={"repo": str(off), "prompt": "Check the logs"}).is_success
    ping.drain()    # its step's recording runs off the start's reply
    assert "first_session" not in _state().get("funnel", {})
    assert ping.app.post("/v1/sessions", json={"repo": str(on), "prompt": "Check the logs"}).is_success
    assert cli_marks == []
    for _ in (off, on):     # the app's reports of both starts, arriving late
        assert ping.app.post(route + "/funnel", json={"step": "first_session"}).json() == {"recorded": False}
    ping.drain()
    assert [body["step"] for body in _bodies(ping, "/funnel")] == ["first_session"]


@pytest.mark.parametrize("hold", [
    pytest.param("login_profile_unread", marks=pytest.mark.variant(
        "an unread login shell held the forget the person asked for, and its second try at launch")),
    # Final privacy review, finding 5: these held it (or let it go direct) unreported.
    pytest.param("login_profile_off", marks=pytest.mark.variant(
        "with `login_shell_env: off` the daemon's forget went direct past a proxy the profile may name")),
    pytest.param("ci", marks=pytest.mark.variant("a CI job's hold of the daemon's forget wasn't reported")),
    pytest.param("airgap, in ci", marks=pytest.mark.variant(
        "an air gap's hold of the forget wasn't reported, or was reported as CI's: Settings then said to "
        "run a command the air gap blocks too")),
])
def test_the_apps_switch_off_forgets_even_when_the_login_shell_is_unread(ping, monkeypatch, hold):
    """The forget the person asked for in Settings waits, never sent around
    a proxy the daemon's failed (or turned off) read of the login profile
    may have named, nor from CI or air-gap mode; the daemon's status says
    why (forget_blocked), and `brindle privacy forget` in a terminal, which
    goes by its own environment, sends it (but under an air gap)."""
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    assert ping.app.get(route).json()["forget_blocked"] is None
    # The daemon (the one process that reads the login shell).
    monkeypatch.setattr(login_shell_env, "_reader", True)
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", hold != "login_profile_unread")
    monkeypatch.setattr(login_shell_env, "enabled", lambda: hold != "login_profile_off")
    if "ci" in hold:
        monkeypatch.setenv("CI", "true")
    if "airgap" in hold:
        config.set_user("airgap", True)
    status = ping.app.post(route, json={"active_ping": False}).json()
    assert _bodies(ping, "/forget") == []
    assert (status["forget_pending"], status["forget_blocked"]) == (True, hold.split(",")[0])
    ping.clock.day += timedelta(days=1)
    ping.app.post(route + "/send")      # the app's next launch: still held
    ping.drain()
    assert _bodies(ping, "/forget") == []
    monkeypatch.setattr(login_shell_env, "_reader", False)      # a command in the person's terminal
    ping.command("privacy", "forget")
    if "airgap" in hold:
        assert _bodies(ping, "/forget") == [] and _state()["forget_pending"]
    else:
        assert _bodies(ping, "/forget") == [{"install": old}] and "forget_pending" not in _state()


@pytest.mark.parametrize("by", [
    "command",
    pytest.param("settings", marks=pytest.mark.variant(
        "the app's Settings switch waited for a held lock for good, or its queued forget never went while "
        "the ping stayed off")),
    pytest.param("airgap", marks=pytest.mark.variant(
        "an air gap written while the lock was held skipped its purge: counts and steps from before "
        "went once it was lifted"))])
def test_a_disable_on_a_held_lock_never_waits_for_good_and_still_purges_and_forgets(ping, monkeypatch, by):
    """A disable (`brindle privacy off`, the Settings switch, an air gap
    written) waits for the ping's locks a bounded while. Held elsewhere past
    it, the opt-out is written all the same, and its purge (and a
    switch-off's forget) is queued: carried out by the next holder of the
    lock, before a turn-on or a send, so nothing collected before the
    disable goes after an off/on, and the old id is forgotten."""
    from brindle import usage_events

    route = "/v1/active-ping"
    ping.app.post(route, json={**seen(), "enabled": True})     # the opt-in a region may require: given
    ping.command("usage-stats", "on")
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    if by != "settings":
        # The Settings row's send has no counts or step to purge (whose
        # purges take the lock): the forget alone has to go.
        usage_events.count("worker_started")
        assert ping.app.post(route + "/funnel", json={"step": "signed_in"}).json() == {"recorded": True}
    disable = {"command": lambda: ping.command("privacy", "off"),
               "settings": lambda: ping.app.post(route, json={"active_ping": False}).raise_for_status(),
               "airgap": lambda: config.set_user("airgap", True)}[by]
    under_held_state_lock(monkeypatch, disable)
    if by == "airgap":
        config.set_user("airgap", False)
    else:
        assert config.user_settings()["active_ping"] is False
        assert ping.app.get(route).json()["forget_pending"] is True
    ping.clock.day += timedelta(days=1)
    if by != "settings":
        # Everything turned back on before anything else took the lock.
        ping.command("privacy", "on")
        ping.command("usage-stats", "on")
        ping.command()
    # The next day's send (the Settings row's, the app's alone with the ping
    # left off: its forget goes all the same).
    ping.app.post(route + "/send")
    ping.drain()
    assert (_bodies(ping, "/funnel"), _bodies(ping, "/usage")) == ([], [])
    assert _bodies(ping, "/forget") == ([] if by == "airgap" else [{"install": old}])
    if by == "settings":    # still off: the opt-in it gave is withdrawn, as by any switch-off
        assert ping.app.get(route).json()["consent"] is None


def under_held_state_lock(monkeypatch, *disables):
    """Run each of ``disables`` in a thread of its own, all at once, while
    another holder keeps the state's lock past their deadline (DISABLE_WAIT
    0); the lock is let go whatever happens, and each must have returned
    within WAIT without raising."""
    monkeypatch.setattr(active_ping, "DISABLE_WAIT", 0.0, raising=False)
    done, failed = [threading.Event() for _ in disables], []

    def run(disable, finished):
        try:
            disable()
        except BaseException as error:  # noqa: BLE001 - reported below
            failed.append(error)
        finally:
            finished.set()

    held = os.open(active_ping._state_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    workers = [threading.Thread(target=run, args=pair, daemon=True) for pair in zip(disables, done)]
    try:
        filelock.acquire(held)
        for worker in workers:
            worker.start()
        finished = all(event.wait(WAIT) for event in done)
    finally:
        os.close(held)      # let a disable still waiting (on the base) go, whatever the outcome
        for worker in workers:
            worker.join(WAIT)
    assert finished and not failed, failed


@pytest.mark.parametrize("reply", [
    pytest.param(503, marks=pytest.mark.variant(
        "a 503 forget lost, sent again the same day, or sent from an air-gapped repo")),
    pytest.param(400, marks=pytest.mark.variant("a forget answered 400 was taken as done"))])
def test_a_forget_that_cant_go_now_waits_never_in_an_air_gap_and_goes_once_a_day(ping, monkeypatch, tmp_path,
                                                                                  reply):
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    ping.replies["/forget"] = reply
    assert "couldn't be sent now" in ping.command("privacy", "forget").stdout
    assert _state()["forget_pending"] == [{"install": old, "base": BASE}]
    ping.command()          # the same day: not tried again
    ping.drain()
    assert len(_bodies(ping, "/forget")) == 1

    ping.clock.day += timedelta(days=1)
    ping.replies["/forget"] = 204
    gapped = tmp_path / "gapped"
    (gapped / ".git").mkdir(parents=True)
    _repo_config(gapped, "config.json", {"airgap": True})
    monkeypatch.chdir(gapped)
    ping.command()
    ping.drain()
    assert len(_bodies(ping, "/forget")) == 1 and _state()["forget_pending"] == [{"install": old, "base": BASE}]

    monkeypatch.chdir(tmp_path)
    ping.command()
    ping.drain()
    assert _bodies(ping, "/forget") == [{"install": old}] * 2
    assert "forget_pending" not in _state()
    assert _bodies(ping)[-1]["install"] == _state()["install"] != old


@pytest.mark.variant("a due funnel send must leave the state lock free for the shell reader to persist an opt-out")
@NO_LOGIN_SHELL
def test_a_send_waiting_for_the_login_shell_read_never_holds_the_lock_that_read_needs(ping, monkeypatch):
    """The daemon's start reads the login shell on a thread; one that finds
    an opt-out keeps it under the state's lock. A send that starts while
    that read is still running waits for it before taking the lock, never
    while holding it, so the read finishes, and the send sees the opt-out."""
    ping.app.post("/v1/active-ping", json=seen())
    assert active_ping.record_funnel("opened")
    ping.clock.seconds += active_ping.APP_DELAY[1]      # the step is due
    gate, joined = threading.Event(), threading.Event()

    def read_output(run=None):
        assert gate.wait(WAIT), "the test never let the shell answer"
        mark = login_shell_env.MARK.encode() + b"\0"
        return b"\0" + mark + b"DO_NOT_TRACK=1\0" + mark

    monkeypatch.setattr(login_shell_env, "enabled", lambda: True)
    monkeypatch.setattr(login_shell_env, "_read_output", read_output)
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", False)

    class Loader(threading.Thread):
        def join(self, timeout=None):
            if threading.current_thread() is sender:
                joined.set()
            return super().join(timeout)

    loader = Loader(target=login_shell_env.load, daemon=True)
    sender = threading.Thread(target=active_ping.send_funnel, daemon=True)
    monkeypatch.setattr(login_shell_env, "_loading", loader)
    loader.start()
    sender.start()
    assert joined.wait(WAIT), "the send never waited for the shell's read"
    gate.set()
    loader.join(WAIT)
    sender.join(WAIT)
    assert not loader.is_alive() and not sender.is_alive(), "the read and the send each waited on the other"
    assert _state()["environment_opt_out"] is True and ping.requests == []


def test_each_funnel_step_waits_its_own_while_and_one_recorded_during_a_send_still_goes(ping, monkeypatch):
    """The real funnel sender: each step goes a random while (APP_DELAY)
    after it was recorded, its own; a step recorded while the sender is
    finishing a dispatch (so no second sender starts) isn't left behind."""
    route = "/v1/active-ping"
    monkeypatch.setattr(active_ping, "schedule_funnel", SCHEDULE_FUNNEL)
    monkeypatch.setattr(active_ping, "_funnel_scheduled", None)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        ping.clock.seconds += seconds

    monkeypatch.setattr(active_ping, "_wait", wait)
    _set_state(notice_seen=active_ping.POLICY_VERSION)     # seen long ago: its while is past
    # The sender is held right after its first send (the state's lock let
    # go), before it decides whether to stop: the late step is recorded and
    # asks for the sender then, while the first one still runs.
    sent_one, recorded = threading.Event(), threading.Event()
    real_send = active_ping.send_funnel

    def send_funnel(**kwargs):
        count = real_send(**kwargs)
        if not sent_one.is_set():
            sent_one.set()
            assert recorded.wait(WAIT), "the test never recorded the late step"
        return count

    monkeypatch.setattr(active_ping, "send_funnel", send_funnel)
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": True}
    assert sent_one.wait(WAIT), "the first step never went"
    sender = active_ping._funnel_scheduled
    assert ping.app.post(route + "/funnel", json={"step": "signed_in"}).json() == {"recorded": True}
    assert active_ping._funnel_scheduled is sender and sender.is_alive()    # no second sender started
    assert [body["step"] for body in _bodies(ping, "/funnel")] == ["opened"]
    recorded.set()
    sender.join(WAIT)
    assert not sender.is_alive()
    assert [body["step"] for body in _bodies(ping, "/funnel")] == ["opened", "signed_in"]
    assert len(waits) == 2 and all(active_ping.APP_DELAY[0] <= w <= active_ping.APP_DELAY[1] for w in waits)


@pytest.mark.variant("a step already old enough to send must wait a fresh delay after notice acknowledgement")
def test_a_step_recorded_before_the_notice_goes_a_while_after_it_is_seen(ping, monkeypatch):
    """The app's launch and its first step come before the notice is shown:
    the real funnel sender sends nothing then, and the step goes a random
    while (APP_DELAY) after the notice is seen, however long it waited."""
    route = "/v1/active-ping"
    monkeypatch.setattr(active_ping, "schedule_funnel", SCHEDULE_FUNNEL)
    monkeypatch.setattr(active_ping, "_funnel_scheduled", None)
    sent_at = []
    monkeypatch.setattr(active_ping, "_wait", lambda seconds: setattr(ping.clock, "seconds",
                                                                      ping.clock.seconds + seconds))
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.seconds)

    def senders():
        for thread in threading.enumerate():
            if thread.name == "brindle-active-ping-funnel":
                thread.join(WAIT)

    ping.app.post(route + "/send")      # the launch: its ping is queued, not run
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": True}
    senders()
    assert ping.requests == []
    ping.clock.seconds += 20 * 60       # the notice is seen 20 minutes later
    seen_at = ping.clock.seconds
    ping.app.post(route, json=seen())
    senders()
    [at] = sent_at
    assert seen_at + active_ping.APP_DELAY[0] <= at <= seen_at + active_ping.APP_DELAY[1]
    assert [body["step"] for body in _bodies(ping, "/funnel")] == ["opened"]


@pytest.mark.parametrize("agent", [
    pytest.param(("BRINDLE_AGENT_ID", "a-1"), id="brindle agent"),
    pytest.param(("CLAUDECODE", "1"), id="coding agent", marks=pytest.mark.variant(
        "a coding agent without BRINDLE_AGENT_ID could turn the ping and usage counts on")),
    pytest.param("parent", id="coding agent's child", marks=pytest.mark.variant(
        "a command whose marker is only on the agent that ran it (its parent) turned them on")),
    # Second reviewer (A), p8_agent.sh: markers stripped with env -i.
    pytest.param("stripped", id="stripped, under the agent's CLI", marks=pytest.mark.variant(
        "env -i under Claude Code, through a shell whose environment macOS hides, turned them on")),
    pytest.param("brindle ancestry", id="stripped, a brindle agent's", marks=pytest.mark.variant(
        "a brindle agent's command with its markers stripped: the CLI never checked the ancestry"))])
def test_cli_detected_agent_can_opt_out_and_cannot_turn_counts_on(ping, monkeypatch, agent):
    """The CLI accepts opt-outs from detected agents and refuses their turn-ons.

    The detected marker or readable ancestry also protects a kept opt-out.
    """
    from brindle.daemon import process_probe

    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command("usage-stats", "on")
    if isinstance(agent, str):
        parent, grandparent = os.getppid(), 4241
        monkeypatch.setattr(cli, "_coding_agent_ancestor", CODING_AGENT_ANCESTOR)
        kernel = {parent: (1, b"HOME=/u\0CLAUDECODE=1\0")} if agent == "parent" else {
            parent: (grandparent, b""), grandparent: (1, b"HOME=/u\0")}     # a shell macOS hides: empty
        monkeypatch.setattr(process_probe, "_read", lambda pid, *, environment, command: (
            (kernel[pid][0], b"", kernel[pid][1] if environment else b"") if pid in kernel else None))
        monkeypatch.setattr(process_probe, "identity", lambda pid: (
            (kernel[pid][0], (_MY_UID,) * 3) if pid in kernel else None))
        build ="/Users/u/.local/share/claude/versions/2.1.334" if agent == "stripped" else "/bin/zsh"
        monkeypatch.setattr(process_probe, "executable", lambda pid: build if pid == grandparent else "/bin/zsh")
        if agent == "brindle ancestry":
            monkeypatch.setattr(peer, "agent_caller", lambda pid: "the caller runs under brindle agent a-1")
    else:
        monkeypatch.setenv(*agent)
    ping.command("usage-stats", "off")
    assert config.user_settings()["usage_stats"] is False
    ping.command("privacy", "off")
    assert config.user_settings()["active_ping"] is False
    with monkeypatch.context() as env:
        env.setenv("DO_NOT_TRACK", "1")
        ping.command("privacy", "status")
    before = (config.user_settings(), _state())
    for args in (("privacy", "on"), ("usage-stats", "on")):
        assert CliRunner().invoke(cli.app, args).exit_code != 0, args
    for turn_on in ({"enabled": True, "clear_environment_opt_out": True}, {"usage_stats": True}):
        if not isinstance(agent, str):   # its own environment shows no agent: the command checked the ancestry
            with pytest.raises(PermissionError):
                active_ping.update(**turn_on)
    assert (config.user_settings(), _state()) == before
    assert ping.app.get(route).json()["environment_opt_out"] is True


ME = 501       # this user in a faked process table (whoever runs the tests, root included)
TERMINAL = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"
CLAUDE_BUILD = "/Users/u/.local/share/claude/versions/2.1.334"
DESKTOP_APP = "/Applications/brindle.app/Contents/MacOS/brindle-desktop"
LINUX_DESKTOP_APP = "/usr/bin/brindle-desktop"
# Windows: the app as a Cargo build, one of the layouts desktop_app_caller knows there (it runs .exe files alone).
WINDOWS_DESKTOP_APP = r"C:\src\brindle\app\src-tauri\target\release\brindle-desktop.exe"
HOST_DESKTOP_APP = {"darwin": DESKTOP_APP, "win32": WINDOWS_DESKTOP_APP}.get(sys.platform, LINUX_DESKTOP_APP)
# A test of the app's macOS or Linux install layout: on Windows desktop_app_caller knows only the Windows
# layout (peer.pidctl.WINDOWS), whatever platform the test tells peer it is.
MAC_OR_LINUX_LAYOUT = pytest.mark.skipif(sys.platform == "win32",
                                         reason="the app's macOS/Linux layout: Windows checks its own "
                                                "(desktop_app_caller), tested in test_peer_windows.py")


def _mine(exe, env=None, argv=None, linux=False):
    """One of this user's processes; its environment ``env`` ({}: one macOS hides reads as empty)."""
    return {"uids": (ME,) * (4 if linux else 3), "exe": exe, "env": env or {}, "argv": argv or [exe]}


def _roots(exe=None, comm=None, real=0, linux=False):
    """Root's (``real``: login's real uid, this user's, its effective and saved root's).
    On Linux another user's file can't be read: only its ``comm`` names it."""
    uids = (0, real, 0, 0) if linux else (0, real, 0)
    return {"uids": uids, "exe": exe, "comm": comm or (exe or "").rsplit("/", 1)[-1]}


def _nondumpable(comm):
    """Linux: this user's, but its environment and its file are kept from this user (sshd's session)."""
    return {"uids": (ME,) * 4, "exe": None, "comm": comm, "nondumpable": True}


GONE = None     # an ancestor that exited while the walk read the one below it
LOGIN = _roots("/usr/bin/login", real=ME)     # how Terminal.app and iTerm2 start a shell


def _fake_kernel(monkeypatch, chain, platform, *, pid=None):
    """The process table the real caller walk reads through process_probe.
    ``chain`` starts at ``pid`` (the command's parent by default), followed
    by each ancestor in turn. The last one's parent is launchd or init."""
    from brindle.daemon import process_probe

    pids = [os.getppid() if pid is None else pid] + list(range(7001, 7000 + len(chain)))
    table = {pid: {**p, "ppid": pids[i + 1] if i + 1 < len(pids) else 1}
             for i, (pid, p) in enumerate(zip(pids, chain)) if p is not GONE}

    def read(pid, *, environment, command):
        p = table.get(pid)
        if p is None or p["uids"][0] != ME:
            return None
        if p.get("nondumpable"):
            raise PermissionError(13, "Permission denied")
        env = b"".join(f"{k}={v}\0".encode() for k, v in p["env"].items())
        return p["ppid"], b"\0".join(a.encode() for a in p["argv"]) if command else b"", env if environment else b""

    def arguments(pid):
        try:
            found = read(pid, environment=False, command=True)
        except OSError:
            return None
        return None if found is None else [a.decode() for a in found[1].split(b"\0") if a]

    monkeypatch.setattr(os, "getuid", lambda: ME, raising=False)
    monkeypatch.setattr(process_probe, "_read", read)
    if sys.platform == "win32":     # there the real one reads the process itself, not through _read
        monkeypatch.setattr(process_probe, "arguments", arguments)
    monkeypatch.setattr(process_probe, "identity", lambda pid: (
        (table[pid]["ppid"], table[pid]["uids"]) if pid in table else None))
    monkeypatch.setattr(process_probe, "executable", lambda pid: table.get(pid, {}).get("exe"))
    monkeypatch.setattr(process_probe, "name", lambda pid: (
        os.path.basename(table[pid]["exe"]) if table.get(pid, {}).get("exe") else table.get(pid, {}).get("comm")))
    monkeypatch.setattr(peer, "sys", SimpleNamespace(platform=platform))
    # The real brindle-agent check, with no brindle agent's pane anywhere (the walk past them is what is tested).
    monkeypatch.setattr(peer, "agent_caller", AGENT_CALLER)
    monkeypatch.setattr(peer, "_agent_panes", peer._Panes)
    monkeypatch.setattr(peer, "_pane_cache", None)
    monkeypatch.setattr(peer, "_pane_refresh", None)


@pytest.mark.parametrize("platform, chain, environ, turned_on", [
    # Re-review blocker B1 (p_login.sh, a1_login.sh): macOS starts a terminal's
    # shell through login, root's for this user (euid 0, ruid this user's).
    pytest.param("darwin", [_mine("/bin/zsh"), LOGIN, _mine(TERMINAL)], {}, True,
                 id="Terminal.app, through login", marks=pytest.mark.variant(
                     "login, root's for this user, ended the walk and refused the person's terminal")),
    pytest.param("darwin", [_mine("/bin/zsh"), LOGIN,
                            _mine("/Applications/iTerm.app/Contents/MacOS/iTerm2")], {}, True,
                 id="iTerm2", marks=pytest.mark.variant("iTerm2's own process must be accepted through login")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine(
        "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)"
    )], {}, True, id="VS Code desktop", marks=pytest.mark.variant(
        "a person's VS Code integrated terminal is accepted without an IDE agent marker")),
    pytest.param("linux", [_mine("/usr/bin/bash", linux=True), _mine("/usr/bin/gnome-terminal-server", linux=True),
                           _mine("/usr/lib/systemd/systemd", linux=True)], {}, True,
                 id="Linux desktop", marks=pytest.mark.variant(
                     "a Linux desktop terminal under the user's service manager is accepted")),
    # p_tmux_detached.sh: detached tmux, its server under launchd, no agent in the chain.
    pytest.param("darwin", [_mine("/bin/zsh", {"TMUX": "/tmp/tmux-501/default,1,0"}),
                            _mine("/opt/homebrew/bin/tmux")], {}, True,
                 id="tmux", marks=pytest.mark.variant("tmux's server detaches to launchd")),
    # Fable, a2_linux_ssh.py: sshd's per-session process is nondumpable.
    pytest.param("linux", [_mine("/usr/bin/bash", {"SSH_TTY": "/dev/pts/0"}, linux=True),
                           _nondumpable("sshd-session"), _roots(comm="sshd-session", linux=True),
                           _roots(comm="sshd", linux=True)], {}, True,
                 id="Linux, over ssh", marks=pytest.mark.variant(
                     "an unreadable sshd-session of this user's ended the walk unverified")),
    # Re-review minor 5: a person's own variables are no agent's.
    pytest.param("darwin", [_mine("/bin/zsh", {"CODEX_HOME": "/u/.codex"}), LOGIN, _mine(TERMINAL)],
                 {"CODEX_HOME": "/u/.codex", "TERM": "dumb"}, True,
                 id="a person's CODEX_HOME and TERM=dumb", marks=pytest.mark.variant(
                     "CODEX_HOME in a profile, or Emacs's TERM=dumb, refused every terminal")),
    # Best effort (rv12): a top the walk doesn't recognise, or can't read, is no agent's.
    # linux_scenarios.out 1b: `ssh host brindle privacy on`, whose parent is sshd's nondumpable session.
    pytest.param("linux", [_nondumpable("sshd-session"), _roots(comm="sshd-session", linux=True),
                           _roots(comm="sshd", linux=True)], {}, True,
                 id="a one-shot ssh command", marks=pytest.mark.variant(
                     "the brindle-agent check couldn't read a nondumpable caller and refused the person")),
    # linux_scenarios2.out 3b: tmux's server reparented to the user's systemd (a subreaper).
    pytest.param("linux", [_mine("/usr/bin/bash", {"TMUX": "/tmp/tmux-1000/default,1,0"}, linux=True),
                           _mine("/usr/bin/tmux", linux=True), _mine("/usr/lib/systemd/systemd", linux=True)],
                 {}, True, id="tmux under systemd --user", marks=pytest.mark.variant(
                     "a top of this user's that names no terminal (systemd --user) refused the person")),
    # linux_scenarios.out 5: VS Code Remote-SSH's server, node daemonized from ssh to init.
    pytest.param("linux", [_mine("/usr/bin/bash", linux=True), _mine("/home/u/.vscode-server/bin/abc/node", argv=[
        "/home/u/.vscode-server/bin/abc/node", "/home/u/.vscode-server/bin/abc/out/server-main.js"], linux=True)],
                 {}, True, id="VS Code Remote-SSH", marks=pytest.mark.variant(
                     "a node server that runs no agent, detached to init, refused the person")),
    # a4_people.sh: tmux whose binary was replaced (brew upgrade) while its server runs.
    pytest.param("darwin", [_mine("/bin/zsh", {"TMUX": "/tmp/tmux-501/default,1,0"}),
                            _mine(None, argv=["tmux"])], {}, True,
                 id="tmux whose binary was replaced", marks=pytest.mark.variant(
                     "a top whose file can't be read refused the person")),
    # p_detach.sh: a shell launchd or init took over (docker exec's shell, a reparent) shows no agent.
    pytest.param("darwin", [_mine("/bin/sh")], {}, True,
                 id="init after a reparent", marks=pytest.mark.variant(
                     "a shell launchd took over was refused with no agent found")),
    # The agent shapes, still refused.
    pytest.param("darwin", [_mine("/bin/bash"), LOGIN, _mine("/usr/bin/script"), _mine("/bin/zsh"),
                            _mine(CLAUDE_BUILD), _mine(TERMINAL)], {}, False,
                 id="an agent's own login -pf", marks=pytest.mark.variant(
                     "the walk ended at login and never reached the agent above it")),
    # Fable B2b, a5_node_agent.sh: npm and pip agents run under node and python.
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/opt/homebrew/Cellar/node/23.1.0/bin/node",
                                                      argv=["node", "--no-warnings", "/opt/homebrew/bin/gemini"]),
                            _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="an npm-installed agent under node", marks=pytest.mark.variant(
                     "an agent CLI run by node passed the executable check")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/bin/python3.12", argv=["python3", "-m", "aider"]),
                            _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="a pip-installed agent run as a module", marks=pytest.mark.variant(
                     "an agent run with python -m passed the executable check")),
    # Re-review 2, blocker 2: an option's value was taken for the script.
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/bin/python3.12", argv=[
        "python3", "-X", "dev", "-Wignore", "-Bm", "aider"]), _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")],
                 {}, False, id="python -X dev -Bm aider", marks=pytest.mark.variant(
                     "python's -X value was taken for the script, and the module behind it went unseen")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/local/bin/node", argv=[
        "node", "--require", "/u/hook.js", "--max-old-space-size=4096",
        "/usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="node --require hook.js claude-code", marks=pytest.mark.variant(
                     "node's --require value was taken for the script")),
    # Review round 3: node 22's --experimental-default-type takes a separate value.
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/local/bin/node", argv=[
        "node", "--experimental-default-type", "module", "/u/.npm-global/bin/claude"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="node --experimental-default-type module claude", marks=pytest.mark.variant(
                     "node's --experimental-default-type value was taken for the script")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/local/bin/node", argv=[
        "node", "--icu_data_dir", "/u/icu", "/u/.npm-global/bin/claude"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="node --icu_data_dir /u/icu claude", marks=pytest.mark.variant(
                     "node's underscore spelling of a value option took its value for the script")),
    # Review round 4: a person's shell under a node helper that is passed an
    # agent's name is a person's (a switch's next argument is the script).
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/usr/local/bin/node", argv=[
        "node", "--no-warnings", "/u/bin/helper.js", "claude"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, True,
                 id="node --no-warnings helper.js claude", marks=pytest.mark.variant(
                     "an argument after the script was taken for an agent's script")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/opt/homebrew/bin/bun", argv=[
        "bun", "--inspect", "/u/.bun/install/global/node_modules/@google/gemini-cli/dist/index.js"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="bun --inspect gemini-cli", marks=pytest.mark.variant(
                     "bun's --inspect (a value only as =) took the script for its value")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/Users/u/.bun/bin/bun", argv=[
        "bun", "--cwd", "/u", "run", "/u/.bun/install/global/node_modules/@google/gemini-cli/dist/index.js"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="bun --cwd /u run gemini-cli", marks=pytest.mark.variant(
                     "bun's run subcommand was taken for the script")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/Users/u/.deno/bin/deno", argv=[
        "deno", "run", "-A", "--config", "deno.json", "npm:@openai/codex"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="deno run --config deno.json npm:codex", marks=pytest.mark.variant(
                     "deno's --config value was taken for the script")),
    # Final review, item 5 (p_python_agent.sh, p_node_title.sh, a3_scripts.py).
    pytest.param("darwin", [_mine("/bin/zsh"), _mine(
        "/opt/homebrew/Cellar/python@3.12/3.12.7/Frameworks/Python.framework/Versions/3.12/Resources/"
        "Python.app/Contents/MacOS/Python", argv=["/opt/homebrew/bin/python3.12", "/u/.venv/bin/aider"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="aider under macOS's framework Python", marks=pytest.mark.variant(
                     "the interpreter's name was matched case-sensitively, so Python ran no agent")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/opt/homebrew/bin/node", argv=["claude"]),
                            _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="node whose process.title is claude", marks=pytest.mark.variant(
                     "an agent that renamed itself (argv[0]) under node passed the script check")),
    pytest.param("darwin", [_mine("/bin/zsh"), _mine("/opt/homebrew/bin/node", argv=[
        "node", "/u/.npm-global/lib/node_modules/@github/copilot/index.js"]),
        _mine("/bin/zsh"), _mine("/opt/homebrew/bin/tmux")], {}, False,
                 id="GitHub Copilot's CLI under node", marks=pytest.mark.variant(
                     "an agent CLI missing from AGENT_EXECUTABLES/AGENT_PACKAGES passed")),
    # An agent found above what can't be read: an ancestor gone ends the walk with none found.
    pytest.param("darwin", [_mine("/bin/zsh"), _nondumpable("sshd-session"), _mine("/usr/local/bin/codex")],
                 {}, False, id="an agent above an unreadable ancestor", marks=pytest.mark.variant(
                     "the walk stopped at this user's nondumpable process and missed the agent above it")),
    pytest.param("darwin", [_mine("/bin/zsh"), LOGIN, GONE], {}, True,
                 id="an ancestor gone", marks=pytest.mark.variant(
                     "a walk cut short by an ancestor that exited refused the person")),
    pytest.param("darwin", [GONE], {}, True,
                 id="the command's parent gone", marks=pytest.mark.variant(
                     "a caller the brindle-agent check couldn't read refused the person")),
])
def test_a_turn_on_walks_the_callers_whole_ancestry(ping, monkeypatch, platform, chain, environ, turned_on):
    """`brindle privacy on` turns the ping on unless an agent is detected:
    the walk (peer.turn_on_refusal, run for real on a faked process table)
    climbs past what it can't read (login, root's for this user; Linux's
    nondumpable sshd session) and refuses under an agent's CLI (by its
    file, or the script node or python runs) found anywhere above. It is
    best effort: whatever it ends on (launchd or init, a top it doesn't
    recognise or can't read, an ancestor gone) goes through."""
    monkeypatch.setattr(cli, "_coding_agent_ancestor", CODING_AGENT_ANCESTOR)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    _fake_kernel(monkeypatch, chain, platform)
    config.set_user("active_ping", False)
    result = CliRunner().invoke(cli.app, ("privacy", "on"))
    assert (result.exit_code == 0, config.user_settings()["active_ping"]) == (turned_on, turned_on), result.output


@pytest.mark.parametrize("while_it_writes", [
    "the write fails",
    pytest.param("opted out again", marks=pytest.mark.variant(
        "a turn-on that cleared every opt-out file once written dropped one made while it wrote")),
])
def test_a_turn_on_ends_an_opt_out_only_once_it_is_written(ping, monkeypatch, while_it_writes):
    """Review round 3, blocker 1: an opt-out whose settings write didn't get
    this process's writer lock is kept only in its own file (config.json
    leaves the ping unset: on by default). A turn-on removes that file only
    once its own write is done, and only the files it saw before writing:
    one whose write fails leaves the ping off, and an opt-out made while it
    writes stands."""
    monkeypatch.setattr(config, "FILE_LOCK_WAIT", 0.01)
    with config._USER_WRITE:        # a writer of this process holds it
        config.update_user("active_ping", lambda _: False, opt_out=True)
    assert "active_ping" not in config._read_json(config.user_config_path())
    assert config.active_ping_setting() is False
    replace = config._replace_json

    def write(path, data):
        if path == config.user_config_path():
            if while_it_writes == "the write fails":
                raise OSError(28, "No space left on device")
            config.mark_opted_out("active_ping")
        return replace(path, data)

    monkeypatch.setattr(config, "_replace_json", write)
    if while_it_writes == "the write fails":
        with pytest.raises(OSError):
            active_ping.update(enabled=True, clear_environment_opt_out=True)
    else:
        active_ping.update(enabled=True, clear_environment_opt_out=True)
    assert config.active_ping_setting() is False


def test_a_switch_off_goes_through_when_the_settings_file_is_malformed(ping):
    """Review round 3, blocker 3: an opt-out kept in its own file finishes
    what follows it (the purge, the forget) when config.json can't be
    parsed, rather than failing at the settings write."""
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.app.post(route + "/send")
    ping.drain()
    old = _state()["install"]
    config.user_config_path().write_text('{"active_ping": tru')
    assert active_ping.forget(turn_off=True) in ("forgotten", "pending")
    assert "active_ping" in config.opted_out_keys()
    assert _state()["install"] != old


@pytest.mark.parametrize("args, keys", [
    (("privacy", "off"), ["active_ping", "usage_stats"]),
    (("usage-stats", "off"), ["usage_stats"]),
])
def test_an_opt_out_is_on_disk_before_a_disable_waits_on_anything(ping, monkeypatch, args, keys):
    """Final review, item 1: the command writes the sticky opt-out before it
    reads the state, reads a repo or waits on a lock, so Ctrl-C at the first
    of them (here, a stopped holder of a lock) still leaves it on disk."""
    from brindle import usage_events

    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt     # the person presses Ctrl-C at the first wait

    read_json = config._read_json
    monkeypatch.setattr(config, "_read_json", lambda path: (
        interrupted() if path == active_ping._state_path() else read_json(path)))
    monkeypatch.setattr(active_ping, "_locked", interrupted)
    monkeypatch.setattr(usage_events, "snapshot_roots", interrupted)
    assert CliRunner().invoke(cli.app, args).exit_code != 0     # Aborted!
    assert config.opted_out_keys() == keys


def test_a_command_that_takes_the_screen_over_never_records_the_notice(ping, monkeypatch):
    """Bare `brindle` attaches tmux at once, which would hide the notice:
    with no terminal on stdin (CliRunner's) it isn't shown or recorded, and
    the next command's output shows it (test_cli_notice_takes_screen: with one)."""
    started = []
    monkeypatch.setattr(cli, "start", lambda **kwargs: started.append(kwargs))
    result = CliRunner().invoke(cli.app, [])
    assert result.exit_code == 0 and started, result.exception
    assert ping.app.get("/v1/active-ping").json()["notice_seen"] is False
    ping.command("--version")
    ping.drain()
    assert ping.app.get("/v1/active-ping").json()["notice_seen"] is True
    assert not _bodies(ping)


def test_nothing_goes_from_ci_but_a_privacy_commands_forget(ping, monkeypatch):
    """In a CI job no ping, funnel step or usage batch goes, nor the daemon's
    forget; `brindle privacy` says why it is off and that the forget waits,
    and `brindle privacy forget` (or off) still asks the server."""
    from brindle import usage_events

    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command("usage-stats", "on")
    ping.command()
    ping.drain()
    old = _bodies(ping)[0]["install"]
    usage_events.count("worker_started")
    ping.clock.day += timedelta(days=1)
    monkeypatch.setenv("CI", "true")
    ping.app.post(route + "/funnel", json={"step": "opened"})
    assert "opened" not in (_state().get("funnel") or {})     # not kept for a later send either
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    status = ping.app.get(route).json()
    assert (status["enabled"], status["active_ping"], status["off_reason"]) == (False, True, "ci")
    assert "CI job" in ping.command("privacy").stdout
    ping.app.post(route, json={"active_ping": False})       # the daemon's forget: held
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in ping.requests] == ["active"]
    assert "forget an earlier install ID is waiting" in ping.command("privacy").stdout
    ping.command("privacy", "forget")
    assert _bodies(ping, "/forget") == [{"install": old}]


@pytest.mark.variant("a same-day replacement after an explicit forget must not create a second install record")
def test_an_id_a_forget_made_never_creates_an_install_record(ping):
    """Forgotten on its first day, the install's next ping (the app's, the
    same day) carries a new id that must not say new: only new: true makes
    the server create an install record."""
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    ping.command("privacy", "forget")
    ping.app.post(route + "/send")
    ping.drain()
    first, second = _bodies(ping)
    assert first["new"] is True and second["install"] != first["install"]
    assert "new" not in second and second["age"] == "0"


@pytest.mark.variant("a detached privacy helper must forget at the original backend and leave activity for work")
def test_a_waiting_forget_goes_to_the_backend_its_id_was_sent_to(ping, monkeypatch):

    from brindle import usage_events

    ping.app.post("/v1/active-ping", json=seen())
    ping.command("usage-stats", "on")
    ping.command()
    ping.drain()
    ping.replies["/forget"] = 503
    ping.command("privacy", "forget")
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", "https://other.example/api/brindle/v1")
    ping.replies["/forget"] = 204
    usage_events.count("worker_started")
    counted_day = ping.clock.day.isoformat()
    ping.clock.day += timedelta(days=1)
    started = []

    def launch_process(args, **kwargs):
        helper_args = args[args.index("_active-ping") + 1:]
        inherited = _kept(args, kwargs)
        started.append((inherited, [str(inherited), *helper_args[1:]]))

    def run_helper():
        _, args = started.pop(0)
        _run_as_helper(args)   # what brindle.entry runs for `_active-ping`

    monkeypatch.setattr(cli, "_launch_active_ping", LAUNCH_ACTIVE_PING)
    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(
        Popen=launch_process, DEVNULL=subprocess.DEVNULL, STARTUPINFO=getattr(subprocess, "STARTUPINFO", None),
        _args_from_interpreter_flags=subprocess._args_from_interpreter_flags,
    ))
    try:
        ping.command("--version")
        ping.command()
        # The work command can queue its own send while the privacy helper holds its reservation.
        run_helper()
        assert [host for host, _, path, _, _ in ping.requests if path.endswith("/forget")] == ["pro.example"] * 2
        assert len(_bodies(ping)) == 1
        assert not _bodies(ping, "/usage")
        assert "forget_pending" not in _state()
        run_helper()
        assert len(_bodies(ping)) == 2
        [batch] = _bodies(ping, "/usage")
        assert batch["events"] == [{"event": "worker_started", "count": 1, "day": counted_day, "surface": "cli"}]
    finally:
        for owned, _ in started:
            _let_go(owned)


@contextmanager
def _daemon_on_tcp():
    """The daemon's app served by its real server on a loopback TCP socket:
    an HTTP connection to it, made by this process."""
    import asyncio
    import socket
    from http.client import HTTPConnection

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()   # connections made before the server is up wait in the backlog
    server = lifecycle.make_server(build_app("token"))
    thread = threading.Thread(target=asyncio.run, args=(server.serve(sockets=[sock]),), daemon=True)
    thread.start()

    def post(body):
        http = HTTPConnection(*sock.getsockname(), ANSWER_WAIT)
        try:
            # A forwarding header can rewrite the scope's client: it must not name the caller.
            http.request("POST", "/v1/active-ping", json.dumps(body),
                         {"Authorization": "Bearer token", "Content-Type": "application/json",
                          "X-Forwarded-For": "10.1.2.3"})
            return http.getresponse().status
        finally:
            http.close()

    try:
        yield post
    finally:
        server.should_exit = True
        thread.join(WAIT)
        sock.close()


@pytest.mark.parametrize("where, parent_env, refused", [
    pytest.param("caller", None, True, marks=pytest.mark.variant(
        "the daemon must check the identified Unix caller's own agent marker before any telemetry opt-in")),
    pytest.param("ancestor", b"HOME=/u\0CLAUDECODE=1\0", True, marks=pytest.mark.variant(
        "a command a coding agent ran (its marker on the agent, the caller's parent) took the notice")),
    pytest.param("ancestor", b"NOTE=say CLAUDECODE=1 here\0HOME=/u\0", False, marks=pytest.mark.variant(
        "a value holding the marker's text (split at whitespace) refused a person")),
    pytest.param("ancestor", b"HOME=/u\0CLAUDECODE= 1\0", True, marks=pytest.mark.variant(
        "a marker whose value starts with a space (split at whitespace) was missed")),
    # Second reviewer (A): an agent that strips its markers (env -i) still runs under its CLI.
    pytest.param("stripped", b"HOME=/u\0", True, marks=pytest.mark.variant(
        "a caller under Claude Code's CLI, its markers stripped, turned the ping on")),
])
def test_daemon_telemetry_checks_for_coding_agent_markers_and_executables(ping, monkeypatch, where, parent_env, refused):
    """A caller whose environment, or an ancestor's, shows a coding agent's
    marker (CLAUDECODE, ...) can't record the notice, turn anything on,
    trigger the app's send or record a first-use step, even on the Unix
    socket that identified it as no brindle agent; its opt-outs still go.
    An environment is read at the kernel's own field boundaries, never
    split at whitespace a value may hold."""
    from brindle.daemon import process_probe

    if where == "caller":
        monkeypatch.setenv("CLAUDECODE", "1")
        app = ping.app
    else:
        # tmux's server at the top: what refuses is the marker or CLI below it.
        kernel = {4242: (4241, b"node\0", b"PATH=/usr/bin\0"), 4241: (4240, b"claude\0", parent_env),
                  4240: (1, b"tmux\0", b"")}
        monkeypatch.setattr(process_probe, "identity", lambda pid: (
            (kernel[pid][0], (_MY_UID,) * 3) if pid in kernel else None))
        monkeypatch.setattr(process_probe, "name", lambda pid: "tmux" if pid == 4240 else "env")

        def read(pid, *, environment, command):
            ppid, args, env = kernel[pid]
            return ppid, args if command else b"", env if environment else b""

        monkeypatch.setattr(process_probe, "_read", read)
        build = "/Users/u/.local/share/claude/versions/2.1.334" if where == "stripped" else "/usr/bin/env"
        monkeypatch.setattr(process_probe, "executable", lambda pid: {4242: HOST_DESKTOP_APP}.get(pid, build))

        async def as_4242(scope, receive, send):
            if scope["type"] in ("http", "websocket"):
                scope[peer.PEER_PID] = 4242
            await inner(scope, receive, send)

        inner = build_app("token")
        app = TestClient(as_4242, headers={"Authorization": "Bearer token"})
    assert app.post("/v1/active-ping/send").status_code == (403 if refused else 200)
    funnel = app.post("/v1/active-ping/funnel", json={"step": "opened"})
    assert funnel.status_code == (403 if refused else 200)
    assert app.post("/v1/active-ping", json={"usage_stats": True}).status_code == (403 if refused else 200)
    assert app.post("/v1/active-ping", json={"active_ping": False}).status_code == 200
    assert app.post("/v1/active-ping", json=seen()).status_code == (403 if refused else 200)
    assert active_ping.status()["notice_seen"] is not refused


@pytest.mark.parametrize("caller", [
    pytest.param("agent", marks=pytest.mark.variant("a brindle agent's process at the far end of a TCP connection")),
    pytest.param("person", marks=pytest.mark.variant("the person's own process, found the same way, goes through")),
    pytest.param("unidentified", marks=pytest.mark.variant("a TCP caller the lookup can't find is refused")),
    pytest.param("in_process", marks=pytest.mark.variant("a request on no socket at all is refused")),
])
def test_tcp_telemetry_resolves_the_socket_peer(ping, monkeypatch, caller):
    """The app talks to the daemon over TCP, where the token is all an agent
    would need: the process at the far end of the connection's own socket is
    looked up (for real here: lsof, /proc, or Windows' TCP table, which
    names it as the connection's peer pid). A process that is an agent's, or a request
    with no process found behind it, can't record the notice or turn
    anything on. Its opt-outs still go."""
    asked = []
    monkeypatch.setattr(peer, "agent_caller", lambda pid: asked.append(pid) or (
        "an agent's process" if caller == "agent" else None))
    if caller == "unidentified":
        monkeypatch.setattr(peer, "tcp_peer_pid", lambda client, server: None)
        monkeypatch.setattr(peer, "pin_tcp_peer", lambda client, server: None)     # Windows' lookup
    refused = caller != "person"
    if caller == "in_process":
        direct = TestClient(build_app("token"), headers={"Authorization": "Bearer token"})
        codes = [direct.post("/v1/active-ping", json=body).status_code
                 for body in (seen(), {"active_ping": True}, {"usage_stats": True}, {"active_ping": False})]
    else:
        with _daemon_on_tcp() as post:
            codes = [post(body) for body in (seen(), {"active_ping": True}, {"usage_stats": True},
                                             {"active_ping": False})]
    assert codes[:3] == ([403] * 3 if refused else [200] * 3)
    assert codes[3] == 200
    assert active_ping.status()["notice_seen"] is not refused
    assert set(asked) == ({os.getpid()} if caller in ("agent", "person") else set())


@pytest.mark.parametrize("platform, transport, chain, pane_failure, expected", [
    pytest.param("darwin", "tcp", [_mine(DESKTOP_APP)], False, 200, id="mac-app-tcp",
                 marks=[pytest.mark.variant("the macOS desktop binary can grant consent over TCP"), MAC_OR_LINUX_LAYOUT]),
    pytest.param("linux", "unix", [_mine(LINUX_DESKTOP_APP, linux=True)], False, 200, id="linux-app-unix",
                 marks=[pytest.mark.variant("the Linux desktop binary can turn telemetry on over the Unix socket"),
                        MAC_OR_LINUX_LAYOUT]),
    pytest.param("linux", "unix", [_mine(f"{LINUX_DESKTOP_APP} (deleted)", linux=True)], False, 200,
                 id="linux-app-upgraded",
                 marks=[pytest.mark.variant("the running Linux desktop app can grant consent after a package upgrade"),
                        MAC_OR_LINUX_LAYOUT]),
    pytest.param("linux", "unix", [_mine("/tmp/.mount_brindlX/usr/bin/brindle-desktop", linux=True)], False, 200,
                 id="appimage", marks=[pytest.mark.variant("the Linux AppImage runs from its mounted image"),
                                       MAC_OR_LINUX_LAYOUT]),
    pytest.param("linux", "tcp", [_mine("/tmp/appimage_extracted_a1b2/usr/bin/brindle-desktop", linux=True)],
                 False, 200, id="appimage-extract-and-run",
                 marks=[pytest.mark.variant("the AppImage runtime puts the extracted image in a temporary directory"),
                        MAC_OR_LINUX_LAYOUT]),
    pytest.param("linux", "unix", [_mine("/home/me/squashfs-root/usr/bin/brindle-desktop", linux=True)],
                 False, 200, id="appimage-manually-extracted",
                 marks=[pytest.mark.variant("manual extraction puts the image under squashfs-root"), MAC_OR_LINUX_LAYOUT]),
    pytest.param("darwin", "tcp", [_mine("/usr/bin/curl")], False, 403, id="detached-curl",
                 marks=pytest.mark.variant("a detached curl with no visible agent in its ancestry cannot grant consent")),
    pytest.param("darwin", "unix", [_mine("/usr/bin/curl", argv=[DESKTOP_APP]), _mine("/bin/zsh")], False, 403,
                 id="ide-curl", marks=pytest.mark.variant("an IDE shell's plain curl, even with the app's argv, is refused")),
    pytest.param("darwin", "unix", [_mine("/tmp/brindle-desktop")], False, 403, id="app-name-only",
                 marks=pytest.mark.variant("an executable with the app's name outside its expected layout is refused")),
    pytest.param("darwin", "tcp", [_mine(DESKTOP_APP), _mine("/opt/bin/codex")], False, 403, id="coding-agent",
                 marks=pytest.mark.variant("TCP must check an ancestor's coding-agent CLI with no marker")),
    pytest.param("darwin", "tcp", [_mine(DESKTOP_APP), _mine("/bin/zsh", {"BRINDLE_AGENT_ID": "a-1"})], False, 403,
                 id="tcp-brindle-agent", marks=pytest.mark.variant(
                     "the TCP guard refuses an app under a brindle agent even without a coding-agent marker")),
    pytest.param("darwin", "unix", [_mine(DESKTOP_APP), _mine("/bin/zsh", {"BRINDLE_AGENT_ID": "a-1"})], False, 403,
                 id="unix-brindle-agent", marks=pytest.mark.variant(
                     "the Unix socket refuses an agent's turn-on but accepts its opt-outs")),
    pytest.param("darwin", "tcp", [GONE], False, 403, id="unreadable",
                 marks=pytest.mark.variant("a named TCP peer that can't be read must be refused")),
    pytest.param("darwin", "tcp", [_mine(DESKTOP_APP)], True, 503, id="pane-failure"),
])
def test_daemon_telemetry_checks_the_named_peer(ping, monkeypatch, platform, transport, chain, pane_failure, expected):
    pid = 7000
    _fake_kernel(monkeypatch, chain, platform, pid=pid)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    monkeypatch.setattr(peer, "names_tcp_peers", lambda: True)
    monkeypatch.setattr(peer, "tcp_peer_pid", lambda client, server: pid)

    if pane_failure:
        def failed_snapshot():
            raise OSError("pane snapshot unavailable")

        monkeypatch.setattr(peer, "_agent_panes", failed_snapshot)

    inner = build_app("token")

    async def connected(scope, receive, send):
        if transport == "unix":
            scope[peer.PEER_PID] = pid
        else:
            scope[peer.PEER_TCP] = (("127.0.0.1", 40000), ("127.0.0.1", 40001))
        await inner(scope, receive, send)

    app = TestClient(connected, headers={"Authorization": "Bearer token"})
    for body in (seen(), {"active_ping": True}, {"usage_stats": True}):
        assert app.post("/v1/active-ping", json=body).status_code == expected
    status = active_ping.status()
    accepted = expected == 200
    assert status["notice_seen"] is accepted
    assert (status["consent"] == "granted") is accepted
    assert status["usage_stats_setting"] is accepted

    active_ping.update(enabled=True, usage_stats=True)
    assert app.post("/v1/active-ping", json={"usage_stats": False}).status_code == 200
    assert config.user_settings()["usage_stats"] is False
    assert app.post("/v1/active-ping", json={"active_ping": False}).status_code == 200
    assert config.user_settings()["active_ping"] is False


@pytest.mark.parametrize("wsl", [
    True,
    pytest.param(False, marks=pytest.mark.variant("an unverified desktop caller gets restart and terminal guidance")),
])
def test_forwarded_telemetry_turn_on_points_to_the_terminal(ping, monkeypatch, wsl):
    from brindle import providers

    monkeypatch.setattr(providers, "is_wsl", lambda: wsl)
    monkeypatch.setattr(peer, "names_tcp_peers", lambda: True)
    monkeypatch.setattr(peer, "tcp_peer_pid", lambda client, server: None)
    inner = build_app("token")

    async def forwarded(scope, receive, send):
        scope[peer.PEER_TCP] = (("127.0.0.1", 40000), ("127.0.0.1", 40001))
        await inner(scope, receive, send)

    app = TestClient(forwarded, headers={"Authorization": "Bearer token"})
    route = "/v1/active-ping"
    active_ping.update(enabled=True, usage_stats=True)
    for setting, command in (("usage_stats", "brindle usage-stats on"), ("active_ping", "brindle privacy on")):
        assert app.post(route, json={setting: False}).status_code == 200
        refused = app.post(route, json={setting: True})
        assert refused.status_code == 403
        error = refused.json()["error"]
        if wsl:
            assert error["code"] == "privacy_wsl_terminal_required"
            assert "WSL terminal" in error["message"]
        else:
            assert error["code"] == "privacy_app_unverified"
            assert error["message"] == (
                "brindle couldn't confirm this request came from the brindle app. Restart brindle, "
                "or run brindle privacy on (or brindle usage-stats on) in your terminal."
            )
        assert command in error["message"]
        assert config.user_settings()[setting] is False
    refused = app.post(route, json=seen())
    assert refused.status_code == 403
    error = refused.json()["error"]
    assert "brindle privacy on" in error["message"]
    assert not active_ping.status()["notice_seen"]
    # Where the record is refused for good (the Windows app into WSL), the
    # app is told the WSL terminal shows the notice; elsewhere it shows it.
    assert app.get(route).json()["notice_in_terminal"] is wsl


@pytest.mark.parametrize("transport, named", [
    pytest.param("unix", False, id="wsl-unix-socket", marks=pytest.mark.variant(
        "the app's banner was hidden for a Unix-socket caller in WSL, whose record the daemon takes")),
    pytest.param("tcp", True, id="wsl-named-tcp-peer", marks=pytest.mark.variant(
        "the app's banner was hidden for a TCP caller WSL can name, whose record the daemon takes")),
])
def test_once_per_person_a_wsl_caller_the_daemon_can_check_is_shown_the_notice_in_the_app(ping, monkeypatch,
                                                                                           transport, named):
    from brindle import providers

    monkeypatch.setattr(providers, "is_wsl", lambda: True)
    monkeypatch.setattr(peer, "names_tcp_peers", lambda: True)
    monkeypatch.setattr(peer, "tcp_peer_pid", lambda client, server: os.getpid() if named else None)
    inner = build_app("token")

    async def connected(scope, receive, send):
        if transport == "unix":
            scope[peer.PEER_PID] = os.getpid()
        else:
            scope[peer.PEER_TCP] = (("127.0.0.1", 40000), ("127.0.0.1", 40001))
        await inner(scope, receive, send)

    app = TestClient(connected, headers={"Authorization": "Bearer token"})
    assert app.get("/v1/active-ping").json()["notice_in_terminal"] is False


@pytest.mark.variant("the CLI help must describe the TCP telemetry check instead of claiming a token is enough")
def test_daemon_tcp_help_describes_the_telemetry_caller_check(monkeypatch):
    # typer decides once, as typer.rich_utils is first imported, to style help for a
    # terminal whenever GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set then: on a CI
    # runner that is whichever test of the process imports it first, with or without
    # those (this file's active-ping fixture removes GITHUB_ACTIONS). Plain help here
    # whatever the process imported before, and whatever the environment forces.
    import typer.rich_utils

    monkeypatch.setattr(typer.rich_utils, "FORCE_TERMINAL", False)
    result = CliRunner().invoke(cli.app, ["daemon", "--help"],
                                env={"COLUMNS": "120", "NO_COLOR": "1", "FORCE_COLOR": "1"})
    assert result.exit_code == 0
    help_text = " ".join(result.output.lower().replace("│", " ").split())
    assert "telemetry turn-ons require a verified desktop app caller over tcp" in help_text


def test_a_name_lookup_that_never_answers_gives_up_by_the_deadline(monkeypatch):
    """The lookup runs within the request's one deadline: a resolver that
    hangs can't hold a send, or whatever waits on it, for ever."""
    hung = threading.Event()
    monkeypatch.setattr(active_ping.socket, "getaddrinfo", lambda *args, **kwargs: hung.wait(WAIT) and [])
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            active_ping._resolve("pro.example", 443, started + 0.05)
    finally:
        hung.set()
    assert time.monotonic() - started < WAIT / 2


@pytest.mark.variant("other tests reach 127.0.0.1 too, but only this one fails when it starts a lookup thread")
def test_an_ip_address_needs_no_lookup_thread(monkeypatch):
    """A literal address (the local server at 127.0.0.1) is used as given: no
    lookup thread to start, which on a loaded Windows runner used up the whole
    request deadline before the connect."""
    def no_thread(*args, **kwargs):
        raise AssertionError("an IP address started a name lookup")

    monkeypatch.setattr(active_ping.threading, "Thread", no_thread)
    infos = active_ping._resolve("127.0.0.1", 443, time.monotonic() + WAIT)
    assert infos and infos[0][4][:2] == ("127.0.0.1", 443)


def _own_login_shell_read(monkeypatch, windows):
    """The daemon's read of the login shell (login_shell_env.load) as this
    test's own, on a platform with a login shell or none (Windows)."""
    for name in ("_values", "_opt_outs", "_opt_outs_read", "_reader"):
        monkeypatch.setattr(login_shell_env, name, getattr(login_shell_env, name))
    monkeypatch.setattr(login_shell_env, "pidctl", SimpleNamespace(WINDOWS=windows))


@pytest.mark.parametrize("windows, fault, reads_on, known", [
    pytest.param(True, None, True, True, id="windows", marks=pytest.mark.variant(
        "Windows' read never answered, so its proxies stayed unknown and nothing was sent")),
    pytest.param(True, None, False, False, id="windows-reads-off", marks=pytest.mark.variant(
        "login_shell_env off must leave the opt-outs unknown on Windows too")),
    pytest.param(False, "exit", True, False, id="failed-read", marks=pytest.mark.variant(
        "only the missing login shell counts as answered: a read that failed stays unknown")),
])
def test_the_daemons_opt_outs_and_proxies_are_known_once_its_read_answered(monkeypatch, windows, fault, reads_on,
                                                                          known):
    """Windows has no login shell: the daemon's read answers at once, finding
    nothing. A read turned off, or one that failed, leaves them unknown."""
    from brindle import config
    from test_login_shell_env import shell

    _own_login_shell_read(monkeypatch, windows)
    monkeypatch.setattr(config, "login_shell_env_setting", lambda: reads_on)
    login_shell_env.load(shell({}, fault))
    assert (login_shell_env.opt_outs_known(), login_shell_env.proxies_known()) == (known, known)


@pytest.mark.parametrize("held_by", [
    pytest.param(None, marks=pytest.mark.variant("the Windows daemon sent no app or command ping at all")),
    pytest.param("consent", marks=pytest.mark.variant("a consent region still holds sends on Windows")),
    *[pytest.param(name, marks=pytest.mark.variant(f"{name} in the Windows daemon's environment must hold sends"))
      for name in active_ping.OPT_OUTS],
])
def test_on_windows_the_daemons_own_environment_governs_its_sends(ping, monkeypatch, held_by):
    """With no login shell to read (Windows), the app's and a command's sends
    go once the notice is seen, and an opt-out in the daemon's own
    environment, or a region that needs an opt-in, keeps every one home."""
    _own_login_shell_read(monkeypatch, True)
    login_shell_env.load()
    if held_by == "consent":
        monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    elif held_by:
        monkeypatch.setenv(held_by, "1")
    ping.app.post("/v1/active-ping/send")
    ping.drain()
    assert ping.requests == []      # the notice not seen yet
    ping.app.post("/v1/active-ping", json=seen())
    ping.app.post("/v1/active-ping/send")
    ping.command()
    ping.drain()
    assert sorted(body["surface"] for body in _bodies(ping)) == ([] if held_by else ["app", "cli"])


_PROXY = "http://who:pw@proxy.corp:3128"


@pytest.mark.parametrize("env, shell_exports, goes", [
    pytest.param({"HTTPS_PROXY": _PROXY}, {}, "tunnel", marks=pytest.mark.variant(
        "a CLI process's own authenticated proxy must work without a login-shell proxy")),
    pytest.param({}, {"HTTPS_PROXY": _PROXY}, "tunnel", marks=[pytest.mark.variant(
        "the daemon reads its proxy from the login shell"), NO_LOGIN_SHELL]),
    pytest.param({"HTTPS_PROXY": _PROXY, "NO_PROXY": "pro.example"}, {}, "direct", marks=pytest.mark.variant(
        "a host NO_PROXY names goes direct")),
    pytest.param({"HTTPS_PROXY": "socks5://proxy.corp:1080"}, {}, "nothing", marks=pytest.mark.variant(
        "a proxy it can't speak: nothing sent, never direct")),
    pytest.param({"NO_PROXY": "other.example"}, {"HTTPS_PROXY": _PROXY}, "tunnel", marks=[pytest.mark.variant(
        "any proxy setting in the daemon's environment hid the login shell's proxy: sent direct"), NO_LOGIN_SHELL]),
    pytest.param({}, {"https_proxy": "who:pw@proxy.corp:3128"}, "tunnel", marks=[pytest.mark.variant(
        "a lower-case, schemeless proxy from the login shell was dropped: sent direct"), NO_LOGIN_SHELL]),
    pytest.param({}, {"HTTPS_PROXY": "http://proxy.corp:port"}, "nothing", marks=[pytest.mark.variant(
        "a proxy the login shell names that is no URL was dropped as no launch proxy: sent direct"),
        NO_LOGIN_SHELL]),
])
def test_the_ping_goes_through_the_proxy_the_environment_names(ping, monkeypatch, env, shell_exports, goes):
    """HTTPS_PROXY (in either case, from the process, or the daemon's read
    of the login shell: each setting from wherever it is set) carries the
    ping, tunnelled to the backend; NO_PROXY sends it direct; a proxy it
    can't speak sends nothing rather than go around it."""
    from test_login_shell_env import shell

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    login_shell_env.load(shell(shell_exports))
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    tunnel = ("pro.example", 443, {"Proxy-Authorization": "Basic " + base64.b64encode(b"who:pw").decode()})
    assert ping.hops == {"tunnel": [("proxy.corp", tunnel)], "direct": [("pro.example", None)], "nothing": []}[goes]


def _serve_once(phase, stop):
    """A loopback server for one connection, stuck in ``phase``: a proxy
    whose CONNECT answer dribbles in ("connect"), or a backend whose answer
    dribbles in a byte at a time ("answer"); or a backend that answers at
    once ("answered"). Also what it saw: that it took the connection
    ("taken"), and that it stopped by itself after WAIT ("gave_up")."""
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(WAIT)
    seen = {}

    def serve():
        try:
            conn, _ = listener.accept()
        except OSError:     # no request came (the test fails on that)
            return
        seen["taken"] = True
        with conn:
            conn.recv(65536)
            if phase == "connect":
                conn.sendall(b"HTTP/1.1 200 Connection established\r\nX-Slow: ")
            elif phase == "answer":
                conn.sendall(b"HTTP/1.1 204 No Content\r\nX-Slow: ")
            elif phase == "answered":
                conn.sendall(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
            # Bounded: a request that isn't cut ends anyway, and fails the test.
            ends = time.monotonic() + WAIT
            while not stop.wait(0.02) and time.monotonic() < ends:
                if phase in ("connect", "answer"):
                    try:
                        conn.sendall(b"a")
                    except OSError:
                        return
            seen["gave_up"] = not stop.is_set()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread, seen


DEADLINE = 0.5


@pytest.mark.parametrize("phase, slow_setup", [
    ("answer", False),
    pytest.param("connect", False, marks=pytest.mark.variant("a proxy's CONNECT answer that dribbles in")),
    pytest.param("connect", True, marks=pytest.mark.variant(
        "building the TLS context (Windows reads its certificate stores) spent the deadline: never sent")),
])
def test_one_deadline_bounds_every_phase_of_a_request(ping, monkeypatch, phase, slow_setup):
    """Each request has one deadline, from the name lookup to the last byte
    of its answer, on a real socket: a proxy's CONNECT answer or the
    backend's that keeps coming a byte at a time (which a timeout per socket
    call never stops) ends by it, so nothing hangs a disable waiting for
    that request. Setting the connection up locally (a TLS context that
    takes a while to build) doesn't spend it: the request is still made."""
    import ssl

    monkeypatch.setattr(active_ping, "NETWORK_DEADLINE", DEADLINE)
    monkeypatch.setattr(active_ping.http.client, "HTTPSConnection", REAL_HTTPS)
    if slow_setup:
        build = ssl._create_default_https_context

        def slow_build(*args, **kwargs):
            threading.Event().wait(DEADLINE + 0.2)
            return build(*args, **kwargs)

        monkeypatch.setattr(ssl, "_create_default_https_context", slow_build)
    stop = threading.Event()
    listener, server, seen = _serve_once(phase, stop)
    port = listener.getsockname()[1]
    if phase == "connect":
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
        base = "https://pro.example/api/brindle/v1"
    else:
        monkeypatch.setenv("BRINDLE_PRO_DEV", "1")
        base = f"http://127.0.0.1:{port}/api/brindle/v1"
    try:
        assert active_ping.post("/usage", {"install": "a" * 32}, base=base) is None
        outlasted = seen.get("gave_up", False)
    finally:
        stop.set()
        server.join(WAIT)
        listener.close()
    assert "taken" in seen, "the request never reached the server"
    # Not timed: a busy machine cuts it late. One that isn't cut ends only when the server gives up.
    assert not outlasted, "the request went on until the server stopped answering"


def test_a_request_on_a_real_socket_gets_its_answer(ping, monkeypatch):
    """A request on a real socket gets its answer, where os.dup refuses a
    socket (as Windows' does: a socket's handle is no file descriptor
    there). Its cutoff's copy of the socket came from os.dup, which failed
    every request on Windows before it was written."""
    import errno

    real_dup = os.dup

    def windows_dup(fd):
        if stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise OSError(errno.EBADF, "Bad file descriptor")
        return real_dup(fd)

    monkeypatch.setattr(os, "dup", windows_dup)
    monkeypatch.setenv("BRINDLE_PRO_DEV", "1")
    stop = threading.Event()
    listener, server, _ = _serve_once("answered", stop)
    try:
        status = active_ping.post("/usage", {"install": "a" * 32},
                                  base=f"http://127.0.0.1:{listener.getsockname()[1]}/api/brindle/v1")
    finally:
        stop.set()
        server.join(WAIT)
        listener.close()
    assert status == 204


def test_a_ping_held_in_connect_while_a_forget_goes_waits_and_goes_a_while_after(ping, monkeypatch):
    """The new id's ping has claimed its day and is connecting when an old
    id's forget dispatch claims its day and starts connecting. The dispatch
    outlasts its initial quiet mark. At its last check the ping finds the
    dispatch in flight: it writes nothing, gives its day back, waits for the
    dispatch to end and its quiet while to pass, and goes then, never right
    beside the forget."""
    sent_at = []
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.seconds)
    _set_state(notice_seen=active_ping.POLICY_VERSION, install="a" * 32,
               install_created=ping.clock.day.isoformat())
    ping_in, ping_go, forget_in, forget_go, deferred = (threading.Event() for _ in range(5))

    def connect():
        if threading.current_thread() is forgetting:
            forget_in.set()
            assert forget_go.wait(WAIT), "the test never let the forget go on"
        elif not ping_in.is_set():
            ping_in.set()
            assert ping_go.wait(WAIT), "the test never let the ping go on"

    real_wait_dispatch = active_ping._wait_for_forget_dispatch

    def wait_dispatch():
        if threading.current_thread() is pinging:
            deferred.set()
        real_wait_dispatch()

    ping.hooks["connect"] = connect
    monkeypatch.setattr(active_ping, "_wait_for_forget_dispatch", wait_dispatch)
    pinging = threading.Thread(target=active_ping.send_if_due)
    forgetting = threading.Thread(target=active_ping.send_forgets, kwargs={"force": True})
    pinging.start()
    try:
        assert ping_in.wait(WAIT), "the ping never connected"
        _set_state(forget_pending=[{"install": "b" * 32, "base": BASE}])
        forgetting.start()
        assert forget_in.wait(WAIT), "the forget never started connecting"
        # The forget dispatch is still going when its quiet mark runs out.
        ping.clock.seconds += active_ping.CLI_DELAY[1] + 1
        ping_go.set()
        assert deferred.wait(WAIT), "the ping didn't wait for the forget dispatch"
        assert ping.requests == [] and "last_sent" not in _state()
    finally:
        ping_go.set()
        forget_go.set()
        if forgetting.ident is not None:
            forgetting.join(WAIT)
        pinging.join(WAIT)
    assert not pinging.is_alive() and not forgetting.is_alive()
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in ping.requests] == ["forget", "active"]
    assert sent_at[1] - sent_at[0] >= active_ping.CLI_DELAY[0]
    assert _state()["last_sent"] == ping.clock.day.isoformat()


@pytest.mark.variant("a dispatch's quiet mark ran out between its ids, while it read and connected unlocked")
def test_a_forget_dispatch_of_two_ids_holds_the_new_ids_ping_until_its_end(ping, monkeypatch):
    """A background dispatch of two old ids: its first request takes longer
    than any quiet while, and its second id reads and connects, holding no
    lock, for longer still. The new id's ping is held all that while (the
    dispatch is in flight between its ids too), and goes a while after its
    end, never between or right beside its requests."""
    sent_at, dials = [], []
    _set_state(notice_seen=active_ping.POLICY_VERSION, install="a" * 32,
               install_created=ping.clock.day.isoformat(),
               forget_pending=[{"install": "b" * 32, "base": BASE}, {"install": "c" * 32, "base": BASE}])
    between, go, deferred = threading.Event(), threading.Event(), threading.Event()

    def request():
        if threading.current_thread() is forgetting and not sent_at:
            ping.clock.seconds += active_ping.CLI_DELAY[1] + 1     # the first request is slow
        sent_at.append(ping.clock.seconds)

    def connect():
        if threading.current_thread() is forgetting:
            dials.append(True)
            if len(dials) == 2:     # the second id, before its locks
                between.set()
                assert go.wait(WAIT), "the test never let the dispatch go on"

    real_wait_dispatch = active_ping._wait_for_forget_dispatch

    def wait_dispatch():
        if threading.current_thread() is pinging:
            deferred.set()
        real_wait_dispatch()

    ping.hooks.update(request=request, connect=connect)
    monkeypatch.setattr(active_ping, "_wait_for_forget_dispatch", wait_dispatch)
    forgetting = threading.Thread(target=active_ping.send_forgets)
    pinging = threading.Thread(target=active_ping.send_if_due)
    forgetting.start()
    try:
        assert between.wait(WAIT), "the dispatch never reached its second id"
        ping.clock.seconds += active_ping.CLI_DELAY[1] + 1     # past every quiet mark written so far
        assert active_ping._quiet_locked(_state(), False)
        pinging.start()
        assert deferred.wait(WAIT), "the ping didn't wait for the dispatch"
        assert [path.rsplit("/", 1)[1] for *_, path, _, _ in ping.requests] == ["forget"]
    finally:
        go.set()
        forgetting.join(WAIT)
        if pinging.ident is not None:   # started
            pinging.join(WAIT)
    assert [path.rsplit("/", 1)[1] for *_, path, _, _ in ping.requests] == ["forget", "forget", "active"]
    assert sent_at[2] - sent_at[1] >= active_ping.CLI_DELAY[0]


@pytest.mark.variant("a connection failure before any request writes must still use up the background dispatch's daily attempt")
def test_a_background_forget_dials_once_a_day_however_its_connections_fare(ping):
    """A background dispatch claims its day before it dials: one whose every
    connection fails (the name lookup, the connect, TLS or a proxy) doesn't
    dial again that day; the next day it does."""
    _set_state(notice_seen=active_ping.POLICY_VERSION, install="a" * 32,
               install_created=ping.clock.day.isoformat(),
               forget_pending=[{"install": "b" * 32, "base": BASE}, {"install": "c" * 32, "base": BASE}])
    dials = []

    def refused():
        dials.append(True)
        raise OSError("connection refused")

    ping.hooks["connect"] = refused
    for _ in range(2):
        assert active_ping.send_forgets() is False
    assert len(dials) == 2      # each id once, the first time only
    ping.clock.day += timedelta(days=1)
    assert active_ping.send_forgets() is False and len(dials) == 4


def test_an_older_read_finishing_late_never_hides_the_air_gap_a_send_saw(ping, tmp_path, monkeypatch):
    """Another request's read of a known repo (the app's status) starts
    before the repo is air-gapped and finishes only after the app's ping,
    once connected, read it afresh and saw the air gap. The ping's checks
    under its locks go by its own read: it stays home."""
    from brindle.db import DB

    monkeypatch.setattr(active_ping, "REPO_CACHE_SECONDS", 60.0)
    monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", 2 * WAIT)    # the older read is slow, not cut off
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY["workspaces"], (str(root),))
    db.conn.commit()
    db.conn.close()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    sent = len(ping.requests)
    real_read, real_locked = active_ping._root_airgapped, active_ping._locked
    read_early, older_go, connected = threading.Event(), threading.Event(), threading.Event()

    def airgapped(path):
        verdict = real_read(path)
        if not read_early.is_set():     # the older request's read: it answers late
            read_early.set()
            assert older_go.wait(WAIT), "the test never let the older read finish"
        return verdict

    def connect():
        _repo_config(root, "config.json", {"airgap": True})
        connected.set()

    @contextmanager
    def locked(path, **kwargs):
        if connected.is_set() and path == active_ping._dispatch_path() and not older_go.is_set():
            older_go.set()      # the older read's verdict lands now, after the fresh one
            older.join(WAIT)
        with real_locked(path, **kwargs):
            yield

    active_ping.forget_repo_verdicts()
    monkeypatch.setattr(active_ping, "_root_airgapped", airgapped)
    older = threading.Thread(target=active_ping.status, kwargs={"app": True})
    older.start()
    try:
        assert read_early.wait(WAIT), "the older request never read the repo"
        ping.hooks["connect"] = connect
        monkeypatch.setattr(active_ping, "_locked", locked)
        ping.app.post(route + "/send")
        ping.drain()
    finally:
        older_go.set()
        older.join(WAIT)
    assert connected.is_set() and ping.requests[sent:] == []


@pytest.mark.variant("a locked check took a repo verdict from an earlier pass the last one never reached")
def test_a_repo_unregistered_after_the_last_read_never_lifts_the_air_gap_it_found(ping, tmp_path, monkeypatch):
    """The app's ping reads the known repos A and B at its claim (neither
    air-gapped). While it connects both are air-gapped; its last read stops
    at A. Before its locks, A leaves the registry: B, which that last read
    never reached, fails closed (an earlier read's allow doesn't count), and
    A's air gap, found by that read, holds. The ping stays home."""
    from brindle.db import DB

    roots = [tmp_path / "a", tmp_path / "b"]
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    for n, root in enumerate(roots):
        (root / ".git").mkdir(parents=True)
        db.conn.execute(KNOWN_BY["workspaces"].replace("'w1'", f"'w{n}'"), (str(root),))
    db.conn.commit()
    route = "/v1/active-ping"
    ping.app.post(route, json=seen())
    ping.command()
    ping.drain()
    sent = len(ping.requests)
    real_locked = active_ping._locked
    connected = []

    def connect():
        for root in roots:
            _repo_config(root, "config.json", {"airgap": True})
        connected.append(True)

    @contextmanager
    def locked(path, **kwargs):
        if connected and path == active_ping._dispatch_path():
            db.conn.execute("DELETE FROM workspaces WHERE repo_root = ?", (str(roots[0]),))
            db.conn.commit()
        with real_locked(path, **kwargs):
            yield

    ping.hooks["connect"] = connect
    monkeypatch.setattr(active_ping, "_locked", locked)
    ping.app.post(route + "/send")
    ping.drain()
    db.conn.close()
    assert connected and ping.requests[sent:] == []


@pytest.mark.parametrize("request_kind", [
    "post", pytest.param("ping", marks=pytest.mark.variant("the day's ping, which takes the locks itself"))])
def test_a_request_waits_for_a_lock_only_until_its_deadline(ping, monkeypatch, request_kind):
    """A request connected while a disable (or anything) holds the dispatch
    lock waits for it only until its own deadline, then gives up unsent: a
    lock held past it never keeps a request whose time is up waiting."""
    monkeypatch.setattr(active_ping, "NETWORK_DEADLINE" if request_kind == "post" else "ACTIVE_DEADLINE", 0.3)
    _set_state(notice_seen=active_ping.POLICY_VERSION)     # seen long ago: its while is past
    held = os.open(active_ping._dispatch_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    filelock.acquire(held)
    if request_kind == "post":
        target, kwargs = active_ping.post, {"route": "/usage", "body": {"install": "a" * 32}}
    else:
        target, kwargs = active_ping.send_if_due, {}
    sending = threading.Thread(target=target, kwargs=kwargs)
    started = time.monotonic()
    try:
        sending.start()
        sending.join(WAIT)
        took = time.monotonic() - started
        assert not sending.is_alive(), "the request waited for the lock past its deadline"
    finally:
        os.close(held)
        sending.join(WAIT)
    assert took < 0.3 + 1.0
    assert ping.requests == []


def test_a_notice_recorded_while_a_send_sets_up_its_wait_is_seen(ping, monkeypatch):
    """The notice is recorded right as the app's send sets up its wait (its
    FIFO made, its ends not yet open; on Windows its event made, its name
    not yet in the folder): the wake doesn't take that waiter for one whose
    process ended and remove it from under it; the send goes at the app's
    earliest send after the notice, nothing a second before."""
    start = ping.clock.seconds
    delays = {"app": [1800.0, 300.0], "cli": [60.0]}
    monkeypatch.setattr(active_ping, "_delay", lambda app: (delays["app" if app else "cli"] or [60.0]).pop(0))
    waits = threading.Semaphore(0)

    def wait(seconds):      # the real wait, each one counted
        waits.release()
        REAL_WAIT(seconds)

    recorded = []

    def then_record(make):      # the waiter's first step, then the notice
        def made(*args, **kwargs):
            it = make(*args, **kwargs)
            if not recorded:    # the daemon records the notice now
                recorded.append(True)
                ping.clock.seconds = start + 120
                active_ping.update(notice_seen=True)
            return it
        return made

    monkeypatch.setattr(active_ping, "_wait", wait)
    if sys.platform == "win32":
        monkeypatch.setattr(wake_event, "create", then_record(wake_event.create))
    else:
        monkeypatch.setattr(os, "mkfifo", then_record(os.mkfifo))
    monkeypatch.setattr(active_ping, "send_in_background", SEND_IN_BACKGROUND)
    monkeypatch.setattr(active_ping, "_scheduled", None)
    sent_at = []
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.seconds - start)

    def at(seconds):
        ping.clock.seconds = start + seconds
        active_ping._wake_waiting_sends()

    ping.app.post("/v1/active-ping/send")       # the launch
    [sender] = [t for t in threading.enumerate() if t.name == "brindle-active-ping"]
    try:
        assert waits.acquire(timeout=WAIT), "the send stopped waiting"
        at(419)
        assert waits.acquire(timeout=WAIT), "the send stopped waiting"
        assert ping.requests == []
        at(420)
        sender.join(WAIT)
    finally:
        at(10 ** 6)
        sender.join(WAIT)
    assert recorded and sent_at == [420]


@pytest.mark.variant("an open FIFO descriptor above FD_SETSIZE must still receive a wakeup")
@pytest.mark.skipif(sys.platform == "win32", reason="os.mkfifo, fcntl and resource.RLIMIT_NOFILE: Windows has no FIFOs or descriptor limit, so there is no FIFO waiter (_Unwoken)")
def test_a_waiter_on_a_descriptor_past_selects_limit_waits_and_wakes(ping, monkeypatch):
    """A long-lived daemon can hand a waiter's FIFO a descriptor past
    select()'s limit (FD_SETSIZE, 1024): its wait still works, and wakes."""
    import fcntl
    import resource

    high = 1500
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    room = high + 64 if hard == resource.RLIM_INFINITY else min(high + 64, hard)
    if room <= high:
        pytest.skip("this system's descriptor limit is below select()'s")
    if soft != resource.RLIM_INFINITY and soft < room:
        resource.setrlimit(resource.RLIMIT_NOFILE, (room, hard))
    real_open = os.open
    moved = []

    def open_high(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path).parent == active_ping._state_path().with_name("active-ping-waiters") and (
                flags & os.O_ACCMODE) == os.O_RDONLY:
            # The lowest free descriptor at ``high`` or above: none in use is touched.
            up = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, high)
            os.close(fd)
            moved.append(up)
            return up
        return fd

    monkeypatch.setattr(os, "open", open_high)
    try:
        waiter = active_ping._Waiter()
        try:
            assert moved and moved[0] >= high
            active_ping._wake_waiting_sends()
            started = time.monotonic()
            waiter.wait(WAIT)
            assert time.monotonic() - started < WAIT / 2
        finally:
            waiter.close()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
