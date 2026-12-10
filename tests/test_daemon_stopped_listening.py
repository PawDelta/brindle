"""A daemon that runs on with no listener, as one did on Windows: asyncio's
proactor closes a server's listening socket for good when an accept fails (a
client that resets mid-accept, WinError 64) and the loop serves on. The daemon
must then go on to exit, and a start that finds such a daemon recorded (alive,
its port refusing every connection) must replace it, never anything else.

These run on any platform: the server, the watch and the start are the real
ones, told that this platform has TCP alone (peer.TCP_ONLY).
"""

import asyncio
import json
import os
import socket
import subprocess
import sys

import pytest

import brindle
from brindle import pidctl
from brindle.daemon import lifecycle, peer
from brindle.daemon.app import build_app
from brindle.daemon.auth import new_token

TOKEN = new_token()
SHUTDOWN_LIMIT = 5.0    # seconds a stopped server may take to return
JOIN_LIMIT = 10.0       # seconds an ended process may take to be reaped


def test_a_daemon_that_stopped_listening_goes_on_to_exit(monkeypatch):
    """The real server and watch, the listener closed under them as the
    proactor leaves it after a failed accept (its socket closed, the server
    told nothing): the watch stops the daemon as a stop does, and its server
    returns, after which serve pauses, cleans up and ends the process."""
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "_is_daemon", lambda pid: False)     # none runs yet
        socks, info = lifecycle.prepare(TOKEN)
    activity = lifecycle.Activity(build_app(TOKEN, port=info["port"]))
    server = lifecycle.make_server(activity)

    async def exercise():
        started, closed, never = asyncio.Event(), asyncio.Event(), asyncio.Event()
        waits = []

        async def wait(seconds):
            waits.append(seconds)
            # The first wait ends once the listener is gone; any later one never does.
            await (closed if len(waits) == 1 else never).wait()

        startup = server.startup

        async def announced(sockets=None):
            await startup(sockets)
            started.set()

        server.startup = announced
        loop = asyncio.get_running_loop()
        stop_serving = loop._stop_serving

        def as_the_proactor(sock):
            if sock.fileno() != -1:     # a listener already closed has nothing left to stop
                stop_serving(sock)

        loop._stop_serving = as_the_proactor
        serving = asyncio.create_task(server.serve(sockets=socks))
        watcher = asyncio.create_task(lifecycle._watch(server, activity, True, wait=wait))
        try:
            await started.wait()
            stop_serving(socks[0])      # its accept failed: the listener closed, the server told nothing
            closed.set()
            await asyncio.wait_for(asyncio.shield(serving), SHUTDOWN_LIMIT)
            assert server.should_exit
            assert watcher.done()
        finally:
            server.should_exit = True
            await serving
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    try:
        asyncio.run(exercise())
    finally:
        lifecycle.cleanup(info)


def _record(pid: int, port: int, token: str, *, listening: bool = True) -> None:
    info = {"socket": None, "port": port, "token": token, "version": brindle.__version__, "pid": pid}
    if pidctl.WINDOWS:
        info["began"] = pidctl.windows_began(pid)
    if listening:
        info["listening"] = True
    lifecycle._write_private(lifecycle.info_path(), json.dumps(info))


@pytest.mark.parametrize("case, replaced", [
    ("refuses", True),
    pytest.param("starting", False, marks=pytest.mark.variant(
        "never said it listened: one still starting refuses too, and must not be ended")),
    ("pausing", False),         # on its way out: its listener closed, its pause under way
    ("listens", False),         # takes connections again by the time it would be ended
    pytest.param("restarted", False, marks=pytest.mark.variant(
        "its record replaced between the look and the end: the re-read must catch it, though its "
        "port still refuses")),
])
def test_a_start_that_finds_an_unreachable_daemon_is_replaced(monkeypatch, brindle_home, case, replaced):
    """A start finds a daemon recorded whose process runs and is a brindle
    daemon's, whose port refuses every connection, though its record says it
    listened: it is ended and the start goes on. Nothing is ended that is
    still starting, pausing, or that changed between the look and the end."""
    monkeypatch.setattr(peer, "TCP_ONLY", True)
    brindle_home.mkdir(parents=True, exist_ok=True)
    with socket.create_server((lifecycle.HOST, 0)) as listener:
        port = listener.getsockname()[1]    # it listened there; closed now, every connection is refused
    again = []
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", "brindle", "daemon"],
                            stdin=subprocess.PIPE)
    try:
        _record(proc.pid, port, "old", listening=case != "starting")
        if case == "pausing":
            (brindle_home / lifecycle.PAUSING_FILE).write_text(f"{proc.pid}\n")
        refuses, looks = getattr(lifecycle, "_refuses", None), []

        def looked(info):
            answer = refuses(info)
            if not looks:       # after the first look, before the one right before the end
                if case == "listens":
                    again.append(socket.create_server((lifecycle.HOST, port)))
                elif case == "restarted":
                    _record(proc.pid, port, "restarted")
            looks.append(answer)
            return answer

        monkeypatch.setattr(lifecycle, "_refuses", looked, raising=False)
        if replaced:
            socks, info = lifecycle.prepare(TOKEN)
            try:
                assert lifecycle.read_info()["pid"] == os.getpid() == info["pid"]
                assert proc.wait(JOIN_LIMIT) != 0       # ended, not exited
            finally:
                for s in socks:
                    s.close()
                lifecycle.cleanup(info)
        else:
            with pytest.raises(lifecycle.DaemonError, match="already running"):
                lifecycle.prepare(TOKEN)
            assert proc.poll() is None      # never ended
    finally:
        proc.kill()
        proc.wait()
        for s in again:
            s.close()
