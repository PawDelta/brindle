"""`brindle daemon stop` where no signal reaches the daemon's handlers (Windows):
it asks the daemon over its API (POST /v1/engine/stop, with the token), and
the daemon stops as on SIGTERM, pausing its sessions on the way out.

These run on any platform: the server, the guard and the route are the real
ones, told that this platform stops its daemon by asking (lifecycle.ASKS_TO_STOP).
"""

import asyncio
import threading
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from brindle import pidctl, procs, upgrade
from brindle.daemon import lifecycle, peer
from brindle.daemon.app import build_app, stop_engine
from brindle.daemon.auth import Guard, new_token

TOKEN = new_token()
JOIN_LIMIT = 10.0       # seconds a stopped server may take to return
ASK_LIMIT = 5.0         # seconds for a request to the test's server


def _post_without_token(port: int) -> int:
    conn = HTTPConnection("127.0.0.1", port, timeout=ASK_LIMIT)
    try:
        conn.request("POST", "/v1/engine/stop", "")
        return conn.getresponse().status
    finally:
        conn.close()


def test_daemon_stop_asks_the_daemon_which_stops_itself_and_is_never_ended(monkeypatch):
    """The whole way, over loopback TCP as on Windows: a request without the
    token changes nothing; `daemon stop` asks with it, straight to the daemon
    whatever proxy is set, the daemon's server shuts down as on SIGTERM, and
    nothing is ended."""
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    monkeypatch.setattr(lifecycle, "ASKS_TO_STOP", True)
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "_is_daemon", lambda pid: False)     # none runs yet
        socks, info = lifecycle.prepare(TOKEN)
    socks[0].listen()
    app = build_app(TOKEN, port=info["port"])
    server = lifecycle.make_server(app)
    app.state.stop_requests = lifecycle.StopRequests(server)     # as serve wires it
    thread = threading.Thread(target=asyncio.run, args=(server.serve(sockets=socks),))
    thread.start()
    ended = []
    try:
        assert _post_without_token(info["port"]) == 401
        assert not server.should_exit       # refused before anything changed

        # A proxy the environment names (here one nobody answers) never sees the token.
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(lifecycle, "_is_daemon", lambda pid: True)
        # daemon.json names this process: it is "alive" while the server serves.
        monkeypatch.setattr(procs, "alive", lambda pid: thread.is_alive())
        monkeypatch.setattr(pidctl, "terminate", ended.append)
        monkeypatch.setattr(pidctl, "kill", ended.append)
        assert lifecycle.stop() == info
        assert not thread.is_alive() and ended == []
    finally:
        server.should_exit = True
        thread.join(JOIN_LIMIT)
        lifecycle.cleanup(info)


@pytest.mark.parametrize("accepted, pausing_until, gone_at, ended_at", [
    pytest.param(False, 15.0, 16.0, None, marks=pytest.mark.variant(
        "a second stop: the first one's daemon has closed its listener and is pausing; "
        "the unanswered request must not end it and cut that pause short")),
    pytest.param(True, None, 30.0, 5.0, marks=pytest.mark.variant(
        "asked, it neither exits nor says it is pausing: ended at STOP_GRACE, not before")),
])
def test_a_stop_by_request_ends_the_daemon_only_once_it_shows_it_wont_go(
        monkeypatch, accepted, pausing_until, gone_at, ended_at):
    now, ended, asked = [0.0], [], []
    info = {"pid": 4242, "socket": None, "port": 1, "token": TOKEN}
    monkeypatch.setattr(lifecycle, "ASKS_TO_STOP", True)
    monkeypatch.setattr(lifecycle, "read_info", lambda: info)
    monkeypatch.setattr(lifecycle, "_is_daemon", lambda pid: True)
    monkeypatch.setattr(lifecycle, "_says_pausing",
                        lambda pid: pausing_until is not None and now[0] < pausing_until)
    monkeypatch.setattr(procs, "alive", lambda pid: now[0] < gone_at and not ended)
    monkeypatch.setattr(pidctl, "terminate", lambda pid: ended.append(("terminate", now[0])))
    monkeypatch.setattr(pidctl, "kill", lambda pid: ended.append(("kill", now[0])))

    def ask(given):
        asked.append(given)
        return accepted

    def wait(seconds):
        now[0] = round(now[0] + seconds, 3)

    assert lifecycle.stop(clock=lambda: now[0], wait=wait, ask=ask) == info
    assert asked == [info]
    assert ended == ([] if ended_at is None else [("kill", ended_at)])


@pytest.mark.variant("a second stop request while one is under way must say so and neither begin "
                     "the stop again nor force it, as a second SIGTERM would")
def test_the_stop_route_needs_the_token_and_leaves_a_stop_under_way_alone():
    server = SimpleNamespace(should_exit=False, force_exit=False)
    app = Starlette(routes=[Route("/v1/engine/stop", stop_engine, methods=["POST"])])
    app.state.stop_requests = lifecycle.StopRequests(server)
    client = TestClient(Guard(app, TOKEN))
    bearer = {"Authorization": f"Bearer {TOKEN}"}

    assert client.post("/v1/engine/stop").status_code == 401
    assert not server.should_exit
    first = client.post("/v1/engine/stop", headers=bearer)
    assert (first.status_code, first.json()["already"], server.should_exit) == (202, False, True)
    second = client.post("/v1/engine/stop", headers=bearer)
    assert (second.status_code, second.json()["already"]) == (202, True)
    assert server.should_exit and not server.force_exit     # not forced, as a second SIGTERM would


def test_an_update_where_exec_ends_the_process_waits_for_the_new_install(monkeypatch):
    """Windows' execv starts the new install under another pid and ends this
    one (and the sidebar's pane): there the new install runs, and this process
    waits for it and leaves with its status."""
    monkeypatch.setattr(upgrade, "IN_PLACE", False)
    monkeypatch.setattr("brindle.app_install.runnable", lambda path: True)
    monkeypatch.setattr("brindle.spawn.in_console", lambda argv: 3)

    def execv(path, argv):
        raise AssertionError("exec'd: this process would end under its client")

    monkeypatch.setattr(upgrade.os, "execv", execv)
    with pytest.raises(SystemExit) as left:
        upgrade._exec(["brindle", "watch", "--sidebar"], None)
    assert left.value.code == 3
