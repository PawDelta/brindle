"""Naming a loopback TCP caller on Windows: the kernel's TCP table and process
handles stand in as fakes (winproc.API), so these run anywhere, except the
last, which asks the real daemon over real loopback on Windows."""

import asyncio
import json
import os
import socket
import struct
import threading
from concurrent.futures import Future
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from brindle import pidctl, tmux
from brindle.daemon import auth, holds, lifecycle, peer, process_probe, winproc
from brindle.daemon.app import build_app
from brindle.daemon.auth import Guard, new_token

ME, OTHER = "S-1-5-21-1", "S-1-5-21-2"
APP, SERVER = ("127.0.0.1", 50123), ("127.0.0.1", 47000)


class _Process:
    def __init__(self, world, pid):
        self.world, self.pid, self.info = world, pid, world.processes[pid]
        world.open_handles += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.info is not None:
            self.world.open_handles -= 1
            self.info = None

    def running(self):
        return self.info.get("running", True)

    def created(self):
        return self.info["created"]

    def user(self):
        return self.info.get("user", ME)

    def image(self):
        return self.info.get("image")

    def parent(self):
        return self.info.get("parent", 0)

    def command_line(self):
        return self.info.get("command", "")

    def arguments(self):
        return self.command_line().split()


class _Windows:
    """Windows' answers: processes by pid (when each began, its user, file,
    parent and command line) and the TCP table's rows."""

    def __init__(self, processes, rows=()):
        self.processes, self.rows, self.open_handles, self.table_reads = processes, list(rows), 0, 0

    def tcp_rows(self, version):
        self.table_reads += 1
        return [r for r in self.rows if ":" in r.local[0]] if version == 6 else \
            [r for r in self.rows if ":" not in r.local[0]]

    def open(self, pid):
        if pid not in self.processes:
            raise winproc.Gone(pid)
        if self.processes[pid].get("closed"):
            raise PermissionError(5, "access denied")
        return _Process(self, pid)

    def me(self):
        return ME

    def children(self, pid):
        return [p for p, info in self.processes.items() if info.get("parent") == pid]


@pytest.fixture
def windows(monkeypatch):
    """Stand in for Windows with a fake of its calls; returns a setter."""
    monkeypatch.setattr(pidctl, "WINDOWS", True)

    def install(processes, rows=()):
        world = _Windows(processes, rows)
        monkeypatch.setattr(winproc, "API", world)
        arguments = {info["command"]: info["arguments"] for info in processes.values() if "arguments" in info}
        monkeypatch.setattr(winproc, "split_command_line", lambda cmd: arguments.get(cmd, cmd.split()))
        return world

    return install


def _row(pid=40, created=2_000, state=winproc.ESTABLISHED, local=APP, remote=SERVER):
    return winproc.TcpRow(local, remote, state, pid, created)


def test_the_tcp_table_is_read_as_windows_lays_it_out():
    v4 = struct.pack("<I4x", 1) + struct.pack("<I4s2s2x4s2s2xIq128x", 5, bytes([127, 0, 0, 1]),
                                            (50123).to_bytes(2, "big"), bytes([127, 0, 0, 1]),
                                            (47000).to_bytes(2, "big"), 40, 2_000)
    v6 = struct.pack("<I4x", 1) + struct.pack("<16s4x2s2x16s4x2s2xIIq128x", bytes(15) + b"\1",
                                            (50123).to_bytes(2, "big"), bytes(15) + b"\1",
                                            (47000).to_bytes(2, "big"), 5, 41, 3_000)
    assert winproc.parse_tcp_table(v4, 4) == [_row()]
    assert winproc.parse_tcp_table(v6, 6) == [winproc.TcpRow(("::1", 50123), ("::1", 47000), 5, 41, 3_000)]
    with pytest.raises(OSError):
        winproc.parse_tcp_table(v4[:-1], 4)


def _refusal(rows, process, why, id):
    return pytest.param(rows, process, False, id=id, marks=pytest.mark.variant(why))


@pytest.mark.parametrize("rows, process, named", [
    pytest.param([_row()], {"created": 1_000}, True, id="its-own-live-process", marks=pytest.mark.variant(
        "the one caller named must be the socket's owner, held open, and nothing else left open")),
    _refusal([_row(remote=("127.0.0.1", 47001))], {"created": 1_000},
             "a connection to another port must never name the daemon's caller", "no-row-to-the-daemon"),
    _refusal([_row(state=8)], {"created": 1_000}, "a closing connection's owner may have passed its socket on",
             "closing-connection"),
    _refusal([_row(pid=41)], {"created": 1_000}, "an owner that is gone names nobody", "owner-gone"),
    _refusal([_row()], {"created": 1_000, "running": False},
             "an owner that exited is not the caller even while its handle keeps the pid",
             "owner-exited-handle-held"),
    _refusal([_row()], {"created": 1_000, "user": OTHER}, "another user's process is never this user's caller",
             "another-users-process"),
    _refusal([_row()], {"created": 2_001}, "a process that took the pid after the socket was bound is not its owner",
             "pid-reused-after-the-socket"),
    _refusal([_row(created=0)], {"created": 1_000}, "without a bind time pid reuse can't be ruled out",
             "no-bind-time"),
    _refusal([_row()], {"created": 1_000, "closed": True}, "a process this user can't open can't be checked",
             "cant-be-opened"),
])
def test_a_tcp_caller_is_named_only_as_its_sockets_own_live_process_of_this_user(windows, rows, process, named):
    world = windows({40: process}, rows)
    pinned = peer.pin_tcp_peer(APP, SERVER)
    assert (pinned is not None) is named
    if named:
        assert (pinned.pid, pinned.birth, world.open_handles) == (40, 1_000, 1)    # held while the request runs
        pinned.close()
    assert world.open_handles == 0      # nothing left open, named or not


class _Base(asyncio.Protocol):
    def __init__(self, app):
        self.app = app

    def connection_made(self, transport):
        pass


def _connection(app):
    sock = SimpleNamespace(family=socket.AF_INET, getpeername=lambda: APP, getsockname=lambda: SERVER)
    protocol = peer.with_peer(_Base)(app)
    protocol.connection_made(SimpleNamespace(get_extra_info=lambda name: sock))
    return protocol


def test_a_windows_tcp_connection_is_named_once_and_held_until_it_and_its_requests_are_gone(windows):
    world = windows({40: {"created": 1_000}}, [_row()])
    seen = []

    async def app(scope, receive, send):
        seen.append((scope.get(peer.PEER_PID), scope.get(peer.PEER_BIRTH), scope[peer.PEER_TCP],
                     world.open_handles))
        if scope.get("lose"):
            protocol.connection_lost(None)      # the client goes while its request still runs
            seen.append(world.open_handles)

    protocol = _connection(app)
    for _ in range(2):      # a kept-alive connection's requests
        asyncio.run(protocol.app({"type": "http"}, None, None))
    assert (world.table_reads, world.open_handles) == (1, 1)    # read once; held while the connection is open
    asyncio.run(protocol.app({"type": "http", "lose": True}, None, None))
    assert seen == [(40, 1_000, (APP, SERVER), 1)] * 3 + [1]    # the running request keeps its process held
    assert world.open_handles == 0
    asyncio.run(protocol.app({"type": "http"}, None, None))     # nothing is named for a lost connection
    assert (seen[-1], world.table_reads) == ((None, None, (APP, SERVER), 0), 1)


def test_a_lookup_its_request_stopped_waiting_for_lets_the_process_go(windows, monkeypatch):
    world = windows({40: {"created": 1_000}}, [_row()])
    release, closed = threading.Event(), threading.Event()
    pin = peer.pin_tcp_peer

    def slow_pin(*ends):
        release.wait()
        pinned = pin(*ends)
        close = pinned.close
        pinned.close = lambda: (close(), closed.set())
        return pinned

    monkeypatch.setattr(peer, "pin_tcp_peer", slow_pin)
    monkeypatch.setattr(peer, "TCP_PIN_LIMIT", 0.01)
    seen = []

    async def app(scope, receive, send):
        seen.append(scope.get(peer.PEER_PID))

    protocol = _connection(app)
    asyncio.run(protocol.app({"type": "http"}, None, None))
    assert seen == [None]       # not named in time: as if unnamed
    protocol.connection_lost(None)
    release.set()
    assert closed.wait(10) and world.open_handles == 0


def test_windows_probes_read_one_held_process_and_trust_only_an_older_live_parent(windows):
    world = windows({
        10: {"created": 100, "image": r"C:\Windows\explorer.exe"},
        20: {"created": 200, "parent": 10, "command": "brindle-desktop.exe --flag"},
        30: {"created": 300, "parent": 25},                          # its parent exited
        31: {"created": 310, "parent": 40},                          # its parent's pid went to a newer process
        40: {"created": 400},
        50: {"created": 500, "parent": 10, "user": OTHER},
    })
    caller = process_probe.process(20, environment=True, command=True)
    assert (caller.pid, caller.ppid, caller.text.strip()) == (20, 10, "brindle-desktop.exe --flag")
    assert [process_probe.process(p).ppid for p in (30, 31)] == [0, 0]
    assert process_probe.process(50) is None and process_probe.process(99) is None
    assert process_probe.identity(50) == (10, (OTHER,))
    assert process_probe.environment(20) == (10, {})       # never read on Windows
    assert process_probe.executable(10) == r"C:\Windows\explorer.exe"
    assert world.open_handles == 0


_CLI_AGENT = "ab" + "1"
_CONFIG = json.dumps({"mcpServers": {"brindle": {"env": {
    "BRINDLE_AGENT_ID": _CLI_AGENT, "BRINDLE_HOME": "/h"}}}})


@pytest.mark.parametrize("caller, agent", [
    pytest.param(20, None, id="the-app-under-explorer", marks=pytest.mark.variant(
        "the app's own Windows ancestry, read through the Windows probes, must not be refused")),
    pytest.param(32, _CLI_AGENT, id="under-an-agents-cli", marks=pytest.mark.variant(
        "with no environment read, an agent's launch command line must still be found up the kernel ancestry")),
    pytest.param(42, "ab2", id="under-an-agents-pane", marks=pytest.mark.variant(
        "a process under an agent's psmux pane must be refused through the Windows parent chain")),
])
def test_windows_callers_are_checked_for_agents_by_their_kernel_ancestry(windows, monkeypatch, caller, agent):
    monkeypatch.setenv("BRINDLE_HOME", "/h")
    windows({
        10: {"created": 100, "image": r"C:\Windows\explorer.exe"},
        20: {"created": 200, "parent": 10, "image": r"C:\Users\p\AppData\Local\brindle\brindle-desktop.exe"},
        30: {"created": 300, "parent": 10, "command": f"claude.exe --mcp-config {_CONFIG}",
             "arguments": ["claude.exe", "--mcp-config", _CONFIG]},
        32: {"created": 320, "parent": 30, "image": r"C:\Windows\System32\curl.exe"},
        40: {"created": 400, "parent": 10, "image": r"C:\Program Files\PowerShell\7\pwsh.exe"},
        42: {"created": 420, "parent": 40, "image": r"C:\Windows\System32\curl.exe"},
    })
    monkeypatch.setattr(peer, "_pane_cache", None)
    monkeypatch.setattr(peer, "_pane_refresh", None)

    def submit(fn):
        job = Future()
        job.set_result({"ab2": [40]})
        return job

    monkeypatch.setattr(peer, "_pane_executor", SimpleNamespace(submit=submit))
    reason = peer.agent_caller(caller)
    assert (reason and reason.rsplit(" ", 1)[-1]) == agent


def _layout(path, shown, why):
    return pytest.param(path, shown, marks=pytest.mark.variant(why))


@pytest.mark.parametrize("path, shown", [
    _layout(r"C:\Users\p\AppData\Local\brindle\brindle-desktop.exe", True, "Tauri's per-user install"),
    _layout(r"C:\Program Files\Brindle\BRINDLE-DESKTOP.EXE", True, "Windows names are matched without case"),
    _layout(r"D:\src\brindle\app\src-tauri\target\release\brindle-desktop.exe", True, "a Cargo build"),
    _layout(r"C:\Users\p\Downloads\brindle-desktop.exe", False, "the right name in no app folder"),
    _layout(r"C:\Users\p\AppData\Local\brindle\brindle-desktop", False, "Windows runs .exe files: the name is exact"),
    _layout(r"brindle\brindle-desktop.exe", False, "a relative path is no kernel path"),
])
def test_the_desktop_app_is_known_on_windows_where_cargo_and_its_installers_put_it(windows, path, shown):
    windows({20: {"created": 200, "image": path}})
    assert peer.desktop_app_caller(20) is shown


def _through_guard(guard, path, scope_extra, token):
    sent = []
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers, **scope_extra}

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(guard(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.mark.parametrize("path, token, checked, status", [
    pytest.param("/v1/holds", None, None, 401, id="hold-route-still-needs-the-token", marks=pytest.mark.variant(
        "a pid named over TCP must not stand in for the token on a hook's route, as a Unix-socket pid does")),
    pytest.param("/v1/jobs/j/kill", None, None, 401, id="job-kill-still-needs-the-token"),
    pytest.param("/v1/jobs/j/kill", "t", None, 200, id="job-kill-by-a-named-agent", marks=pytest.mark.variant(
        "the main path: an agent named over TCP, with the token, is let through on an agent's route")),
    pytest.param("/v1/meta", "t", "the caller runs under brindle agent ab1", 403, id="agent-refused-on-a-person-route",
                 marks=pytest.mark.variant("a caller named over TCP gets the agent check on a person's route")),
    pytest.param("/v1/meta", "t", peer.CALLER_UNREAD, 200, id="unread-caller-keeps-the-token-rule",
                 marks=pytest.mark.variant("a caller that can't be read keeps today's token rule there")),
    pytest.param("/v1/meta", None, peer.CALLER_UNREAD, 401, id="unread-caller-without-the-token",
                 marks=pytest.mark.variant("an unread caller still needs the token")),
])
def test_the_guard_takes_a_pid_named_over_tcp_with_the_token_still_required(monkeypatch, path, token, checked,
                                                                            status):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(peer, "agent_caller", lambda pid: checked)
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"ab1"})
    named = {peer.PEER_TCP: (APP, SERVER), peer.PEER_PID: 40, peer.PEER_BIRTH: 1_000}
    assert _through_guard(Guard(app, "t"), path, named, token) == status


@pytest.mark.variant("Windows reuses pids quickly: a cached pass must not carry over to a new process")
def test_the_guard_never_reuses_one_processs_check_for_another_with_its_pid(monkeypatch):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    answers = iter([None, "the caller runs under brindle agent ab1"])
    monkeypatch.setattr(peer, "agent_caller", lambda pid: next(answers))
    guard = Guard(app, "t")
    first = {peer.PEER_TCP: (APP, SERVER), peer.PEER_PID: 40, peer.PEER_BIRTH: 1_000}
    assert _through_guard(guard, "/v1/meta", first, "t") == 200
    assert _through_guard(guard, "/v1/meta", {**first, peer.PEER_BIRTH: 5_000}, "t") == 403


@pytest.mark.parametrize("windows_os, over_tcp, token, status", [
    pytest.param(True, True, "t", 200, id="windows-agent-stops-gracefully", marks=pytest.mark.variant(
        "a refused ask turns brindle daemon stop on Windows into a hard kill")),
    pytest.param(True, True, None, 401, id="windows-stop-still-needs-the-token", marks=pytest.mark.variant(
        "skipping the agent check must not skip the token")),
    pytest.param(False, False, "t", 403, id="unix-agent-stop-still-refused", marks=pytest.mark.variant(
        "Unix stops by signal: an agent's ask there stays refused")),
])
def test_an_agent_may_ask_the_daemon_to_stop_on_windows_only(monkeypatch, windows_os, over_tcp, token, status):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(pidctl, "WINDOWS", windows_os)
    monkeypatch.setattr(peer, "agent_caller", lambda pid: "the caller runs under brindle agent ab1")
    caller = {peer.PEER_PID: 40, **({peer.PEER_TCP: (APP, SERVER), peer.PEER_BIRTH: 1_000} if over_tcp else {})}
    assert _through_guard(Guard(app, "t"), auth.ENGINE_STOP, caller, token) == status


TOKEN = new_token()


@pytest.fixture
def port(monkeypatch, db):
    """A daemon serving on TCP alone, as on Windows."""
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    monkeypatch.setattr(lifecycle, "_is_daemon", lambda pid: True)
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: {})
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "_is_daemon", lambda pid: False)
        socks, info = lifecycle.prepare(TOKEN)
    socks[0].listen()
    server = lifecycle.make_server(build_app(TOKEN, port=info["port"]))
    thread = threading.Thread(target=asyncio.run, args=(server.serve(sockets=socks),))
    thread.start()
    try:
        yield info["port"]
    finally:
        server.should_exit = True
        thread.join(10)
        lifecycle.cleanup(info)


@pytest.mark.skipif(not pidctl.WINDOWS, reason="reads this process through Windows' own calls")
@pytest.mark.variant("Windows answers another structure for a PROCESS_BASIC_INFORMATION asked at the wrong length")
def test_the_real_windows_probe_reads_this_processs_parent():
    assert process_probe.process(os.getpid()).ppid == os.getppid()


@pytest.mark.skipif(not pidctl.WINDOWS, reason="names the caller from Windows' own TCP table")
@pytest.mark.variant("the real kernel TCP table, through the real loopback transport, names this process")
def test_the_real_daemon_names_this_process_behind_a_loopback_request(port, monkeypatch):
    asked = []

    def checked(answer):
        return lambda pid: (asked.append(pid), answer)[1]

    monkeypatch.setattr(peer, "agent_caller", checked(None))
    monkeypatch.setattr(peer, "desktop_app_caller", checked(True))
    monkeypatch.setattr(peer, "coding_agent_refusal", checked("it runs under the test's agent"))
    conn = HTTPConnection("127.0.0.1", port, timeout=holds.CALL_SECONDS)
    try:
        conn.request("POST", "/v1/active-ping", json.dumps({"usage_stats": True}),
                     {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        answer = conn.getresponse()
        body = answer.read()
    finally:
        conn.close()
    assert answer.status == 403, body
    assert asked == [os.getpid()] * 3       # each check asked about this very process
    assert auth.CALLER_UNCHECKED.encode() not in body
