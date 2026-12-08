"""The daemon where it has no Unix socket (native Windows): loopback TCP and the token.

These run on any platform: the sockets, the server, the guard and the clients
are the real ones, told that this platform has TCP alone (peer.TCP_ONLY).
"""

import asyncio
import json
import os
import stat
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from brindle import pidctl, private_file, tmux
from brindle.daemon import holds, lifecycle, peer
from brindle.daemon.app import build_app
from brindle.daemon.auth import new_token
from brindle.db import Agent, Workspace

TOKEN = new_token()


@pytest.fixture
def port(monkeypatch):
    """The port of a daemon that serves on TCP alone, started as `brindle daemon` starts it."""
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    monkeypatch.setattr(lifecycle, "_is_daemon", lambda pid: True)
    # The daemon is this test's process: how a client tells it from a listener an agent
    # named in daemon.json (holds._daemon_behind) is tested on its own.
    monkeypatch.setattr(holds, "_daemon_behind", lambda sock, info: info["port"] == sock.getpeername()[1])
    # No panes. A snapshot, as tmux gives it: on Windows each caller is named, and checked against it.
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: tmux.PaneSnapshot(None))
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "_is_daemon", lambda pid: False)     # none runs yet
        socks, info = lifecycle.prepare(TOKEN)
    assert info["socket"] is None and socks[0].getsockname() == ("127.0.0.1", info["port"])
    socks[0].listen()       # connections made before the server is up wait in the backlog
    server = lifecycle.make_server(build_app(TOKEN, port=info["port"]))
    thread = threading.Thread(target=asyncio.run, args=(server.serve(sockets=socks),))
    thread.start()
    try:
        yield info["port"]
    finally:
        server.should_exit = True
        thread.join(10)
        lifecycle.cleanup(info)


def _ask(port: int, method: str, path: str, headers: dict[str, str], body: str = "{}") -> int:
    conn = HTTPConnection("127.0.0.1", port, timeout=holds.CALL_SECONDS)
    try:
        conn.request(method, path, body if method == "POST" else None, headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_tcp_serves_nothing_without_the_whole_token_and_no_route_that_needs_a_pid(port, db, capfd):
    db.add_workspace(Workspace("w", "/r", "feat", "worktree", "feat", "main", "/r", None, "brindle-x", 0))
    db.add_agent(Agent("sup", "w", "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    db.add_agent(Agent("a", "w", "developer", "claude", "sup", "assign", "idle", "", None, 0))
    # A route of the person's, and one that takes no token on the Unix socket (a hook's).
    for method, path in (("GET", "/v1/meta"), ("POST", "/v1/holds/app")):
        refused = [{}, _bearer("wrong"), _bearer(TOKEN[:-1]), _bearer("")]
        assert [_ask(port, method, path, headers) for headers in refused] == [401] * 4, path
        assert _ask(port, method, path, _bearer(TOKEN)) == 200, path
    assert _ask(port, "POST", "/v1/holds/app", {**_bearer(TOKEN), "Origin": "https://example.com"}) == 403
    # The token says which user calls, never which agent: what must know the agent refuses.
    conn = holds.daemon_connection(holds.CALL_SECONDS)
    hold = {"agent_id": "a", "request_id": "r", "digest": "d", "nonce": "n", "hold_until": 1}
    for path, body in (("/v1/holds", hold), ("/v1/holds/r/supervise", {"agent_id": "a", "answer": "allow"}),
                       ("/v1/launch-env", {"agent_id": "a"}), ("/v1/jobs/j/kill", {}),
                       ("/v1/jobs/reserve", {"owner_agent_id": "a", "argv": ["true"], "request_key": "k"})):
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        answer = conn.getresponse()
        answer.read()
        assert answer.status == 403, path
    conn.close()
    printed = capfd.readouterr()
    assert TOKEN not in printed.out + printed.err


def test_a_tcp_peer_windows_names_reaches_a_route_that_must_know_its_agent_once_per_connection(port, db,
                                                                                                monkeypatch):
    """Windows names the process behind a loopback connection from its TCP
    table (peer.pin_tcp_peer, faked here): a pane's ask for its launch
    settings, which must know the calling agent, is answered over TCP, the
    table read once for the connection's two requests and the process let go
    when it closes. A connection whose caller can't be named is refused."""
    from brindle.daemon import launch_env

    db.add_workspace(Workspace("w", "/r", "feat", "worktree", "feat", "main", "/r", None, "brindle-x", 0))
    db.add_agent(Agent("a", "w", "developer", "claude", None, "assign", "idle", "", None, 0))
    lookups, let_go = [], threading.Event()

    def lookup(client, server):
        lookups.append((client, server))
        return peer.PinnedPeer(SimpleNamespace(pid=4321, close=let_go.set), 1_000) if len(lookups) == 1 else None

    monkeypatch.setattr(peer, "pidctl", SimpleNamespace(WINDOWS=True))     # with_peer alone is told it is Windows
    monkeypatch.setattr(peer, "pin_tcp_peer", lookup)
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"a"} if pid == 4321 else set())
    monkeypatch.setattr(launch_env, "_additions", lambda agent_id: {"HTTPS_PROXY": "http://proxy.test:3128"})
    conn = holds.daemon_connection(holds.CALL_SECONDS)      # a pane's client: TCP, with the token
    try:
        for _ in range(2):
            conn.request("POST", "/v1/launch-env", json.dumps({"agent_id": "a"}), {"Content-Type": "application/json"})
            answer = conn.getresponse()
            assert (answer.status, json.loads(answer.read())) == (200, {"env": {"HTTPS_PROXY": "http://proxy.test:3128"}})
        client = conn.sock.getsockname()[:2]
    finally:
        conn.close()
    assert let_go.wait(10)
    assert lookups == [(client, ("127.0.0.1", port))]
    assert _ask(port, "POST", "/v1/launch-env", _bearer(TOKEN), json.dumps({"agent_id": "a"})) == 403
    assert len(lookups) == 2


def test_clients_use_tcp_there_and_the_unix_socket_elsewhere(port, monkeypatch):
    assert holds.post("/v1/holds/app", {}, holds.CALL_SECONDS) == (200, {"connected": False})
    # A daemon that died left daemon.json: its port may be anyone's, so nothing is sent there.
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "_is_daemon", lambda pid: False)
        assert holds.post("/v1/holds/app", {}, holds.CALL_SECONDS) is None
    monkeypatch.setattr(peer, "TCP_ONLY", False)
    conn = holds.daemon_connection(holds.CALL_SECONDS)
    assert isinstance(conn, holds._UnixConnection) and conn._path == str(lifecycle.socket_path())


class _AllowEverything(BaseHTTPRequestHandler):
    """A listener of an agent's: whatever a hook asks, the person allowed it."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"held": True, "joined": False, "answer": "allow_once"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("listener", [
    "agent",
    pytest.param("unreadable", marks=pytest.mark.variant("a listener whose ancestry can't be read is refused, "
                                                         "not let through by an exception")),
    "daemon",
])
def test_a_hook_takes_no_answer_from_a_listener_an_agent_names_in_the_daemon_file(brindle_home, monkeypatch,
                                                                                  listener):
    """On Windows a hook finds the daemon in daemon.json, which any process
    of this user can rewrite, an agent's too: to name a listener of its own,
    with that listener's pid and when it began, which is all
    lifecycle.running can check of a file there. The hook takes an answer
    only from the process the kernel's TCP table names behind its
    connection, when that is the file's pid and no agent's process
    (peer.agent_caller); one it can't check is refused too."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AllowEverything)
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    pid = os.getpid()       # the listener runs in this process
    brindle_home.mkdir(parents=True, exist_ok=True)
    lifecycle.info_path().write_text(json.dumps({
        "pid": pid, "began": pidctl.windows_began(pid) if pidctl.WINDOWS else None,
        "port": server.server_address[1], "token": "forged", "socket": None}))
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    monkeypatch.setattr(holds, "_DAEMONS", set(), raising=False)
    if not pidctl.WINDOWS:      # what Windows makes of that file, and what its TCP table names behind the port
        monkeypatch.setattr(lifecycle, "_is_daemon", lambda p: p == pid)
        monkeypatch.setattr(holds, "_listener", lambda sock: peer.PinnedPeer(
            SimpleNamespace(pid=pid, close=lambda: None), 1), raising=False)

    def agent_caller(p):
        if listener == "unreadable":
            raise RuntimeError("the agent panes can't be read")
        return "the caller runs under brindle agent wk" if listener == "agent" and p == pid else None

    monkeypatch.setattr(peer, "agent_caller", agent_caller)
    try:
        got = holds.Holder("wk", "r", "d").wait(0)
    finally:
        server.shutdown()
        server.server_close()
        serving.join(10)
    assert got == ((True, "allow_once") if listener == "daemon" else (False, None))


@pytest.mark.parametrize("folder", [
    pytest.param(False, id="open-file", marks=pytest.mark.variant(
        "a leftover file open to others is never written into, and on Windows can't be removed")),
    pytest.param(True, id="folder", marks=pytest.mark.variant(
        "a leftover that can't be removed on any platform must not stop the daemon writing its file")),
])
def test_the_token_never_goes_into_a_file_someone_else_could_open(brindle_home, monkeypatch, folder):
    # Left by a dead process that had this pid where the temporary file once went, open to all,
    # and opened by someone; or a folder there, which no unlink removes.
    brindle_home.mkdir(parents=True, exist_ok=True)
    left = lifecycle.info_path().with_name(f".{lifecycle.info_path().name}.{os.getpid()}")
    if folder:
        left.mkdir()
    else:
        left.write_text("")
        left.chmod(0o644)
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    with open(os.devnull if folder else left) as reader:
        old = os.umask(0)
        try:
            socks, info = lifecycle.prepare(TOKEN)
        finally:
            os.umask(old)
        socks[0].close()
        assert reader.read() == ""
    if pidctl.WINDOWS:      # no modes there: its ACL names this user alone
        fd =os.open(lifecycle.info_path(), os.O_RDONLY)
        try:
            private_file.check_file(fd)
        finally:
            os.close(fd)
    else:
        assert stat.S_IMODE(lifecycle.info_path().stat().st_mode) == 0o600
    assert lifecycle.read_info()["token"] == TOKEN
    lifecycle.cleanup(info)


@pytest.mark.variant("on Windows the replace is refused while a reader that doesn't share delete has the file open")
def test_the_daemon_rewrites_its_file_while_a_client_reads_it(brindle_home):
    # A client reads daemon.json just as the daemon writes it anew (its port, a restart's token).
    brindle_home.mkdir(parents=True, exist_ok=True)
    path = lifecycle.info_path()
    old, new = {"pid": 1, "token": "old"}, {"pid": 2, "token": "new"}
    lifecycle._write_private(path, json.dumps(old))
    with private_file.open_shared(path) as reader:
        lifecycle._write_private(path, json.dumps(new))
        assert json.loads(reader.read()) == old      # what it opened
    assert lifecycle.read_info() == new


class _Kernel32:
    """One running Windows process, whose handle is its pid: when it began, and what was ended."""

    def __init__(self, began):
        self.began, self.ended = began, []

    def OpenProcess(self, access, inherit, pid):
        return pid

    def GetExitCodeProcess(self, pid, code):
        code._obj.value = 1 if pid in self.ended else 259      # 259: it runs
        return 1

    def GetProcessTimes(self, pid, created, *rest):
        created._obj.dwHighDateTime, created._obj.dwLowDateTime = divmod(self.began, 2 ** 32)
        return 1

    def TerminateProcess(self, pid, code):
        self.ended.append(pid)
        return 1

    def CloseHandle(self, handle):
        return 1


def test_stop_on_windows_ends_the_daemon_and_no_process_that_got_its_pid(brindle_home, monkeypatch):
    began, pid = 134_000_000_000_000_000, 4242
    brindle_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(lifecycle, "ASKS_TO_STOP", True)
    for now, ended in ((began + 1, []), (began, [pid])):
        kernel = _Kernel32(now)
        monkeypatch.setattr(pidctl, "_kernel32", lambda kernel=kernel: kernel)
        lifecycle.info_path().write_text(json.dumps({"pid": pid, "began": began, "port": 1, "token": TOKEN}))
        assert (lifecycle.running() is not None) == bool(ended)
        clock = [0.0]
        # Asked, it doesn't answer and doesn't say it's pausing: ended once STOP_GRACE is over.
        lifecycle.stop(clock=lambda: clock[0], wait=lambda s: clock.__setitem__(0, clock[0] + s),
                       ask=lambda info: False)
        assert kernel.ended == ended
        assert lifecycle.read_info() is None      # its file goes either way
