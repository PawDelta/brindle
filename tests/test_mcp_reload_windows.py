"""A running ``brindle mcp`` moving onto a new install where there is no exec
in place (Windows): it starts the new install beside itself and passes its
client on to it. Over real OS pipes, with select's wait on them made to fail on
every platform, as on Windows."""

import json
import os
import select
import sys
import threading

import anyio
import mcp_types
import pytest
from mcp.shared.message import SessionMessage

from brindle import mcp_server, mcp_stdio, upgrade

LISTEN_ACK = "notifications/subscriptions/acknowledged"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"


@pytest.fixture
def pipes(monkeypatch):
    """(server's stdin, server's stdout, client's write end, client's read end)."""
    async def not_a_socket(fd):
        raise OSError(10038, "An operation was attempted on something that is not a socket")

    monkeypatch.setattr(anyio, "wait_readable", not_a_socket)
    monkeypatch.setattr(anyio, "wait_writable", not_a_socket)
    monkeypatch.delattr(select, "PIPE_BUF", raising=False)
    to_server, from_client = os.pipe()
    from_server, to_client = os.pipe()
    return to_server, to_client, from_client, from_server


def _line(**message) -> bytes:
    return json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"


def _answer(request: dict, name: str) -> bytes:
    if request["method"] == "subscriptions/listen":
        return _line(method=LISTEN_ACK, params={"_meta": {SUBSCRIPTION: request["id"]}})
    return _line(id=request["id"], result={"from": name})


async def _in_process(recv, send):
    """This process's own server: answers each request as "in-process"."""
    async with recv, send:
        async for item in recv:
            message = getattr(item, "message", None)
            if isinstance(message, mcp_types.JSONRPCRequest):
                await send.send(SessionMessage(mcp_types.jsonrpc_message_adapter.validate_json(
                    _answer(message.model_dump(by_alias=True, exclude_unset=True), "in-process"))))


class _NewInstall:
    """A newer install's server, on its own pipes and thread: records what it
    is sent and answers each request with its name, until its input ends.
    ``keeps_output``: it doesn't close its output at EOF until ``release``.
    ``dies_after``: it ends (its output closes) after that many answers."""

    def __init__(self, name: str, *, keeps_output: bool = False, dies_after: int | None = None) -> None:
        self.name, self.got, self.keeps_output, self.dies_after = name, [], keeps_output, dies_after
        self.release = threading.Event()
        self._in, self._to_it = os.pipe()
        self._from_it, self._out = os.pipe()
        self.thread = threading.Thread(target=self._serve, daemon=True)     # a failed test doesn't wait on it
        self.thread.start()

    def _serve(self) -> None:
        answered = 0
        with open(self._in, "rb") as requests, open(self._out, "wb", buffering=0) as answers:
            for raw in requests:
                message = json.loads(raw)
                self.got.append(message)
                if "id" in message and "method" in message:
                    answers.write(_answer(message, self.name))
                    answered += 1
                    if answered == self.dies_after:
                        return
            if self.keeps_output:
                self.release.wait()

    def _close(self, fd: int) -> None:
        if fd in self._open:
            self._open.discard(fd)
            os.close(fd)

    def backend(self) -> mcp_stdio.Backend:
        self._open = {self._to_it, self._from_it}

        def wait():
            self.thread.join()
            self._close(self._from_it)

        return mcp_stdio.Backend(self._to_it, self._from_it, lambda: self._close(self._to_it), wait)

    def end(self) -> None:
        """Let it end, and close what the server under test left open of it."""
        self.release.set()
        self.thread.join()
        for fd in list(self._open):
            self._close(fd)


SERVE_LIMIT = 30.0      # seconds a test's server may take: a hang fails the test instead


def _serve(conn, client) -> None:
    thread = threading.Thread(target=client)
    thread.start()

    async def serve():
        with anyio.fail_after(SERVE_LIMIT):
            await conn.serve(_in_process)

    try:
        anyio.run(serve)
    finally:
        # Its output first: the client sees EOF and closes its end, which ends a read of the
        # server's input still under way (a backend died mid-serve). On Windows that read holds
        # the fd's lock, and closing the input before it returns would wait on the client forever.
        os.close(conn.out_fd)
        thread.join()
        os.close(conn.in_fd)


def test_each_update_moves_the_client_onto_the_newest_install_with_its_session(monkeypatch, pipes):
    """Updates under one client: each time, once idle, the new install is
    started and given the client's session (its initialize, answered to
    nobody, and its open listen, whose acknowledgement the client already
    has), then the request that found it; the install it replaces is closed,
    so one process stands between the client and the newest install. One
    that can't start (v2b: its check fails) leaves the backend serving."""
    to_server, to_client, from_client, from_server = pipes
    stamp = ["v1"]
    monkeypatch.setattr(upgrade, "stamp", lambda: stamp[0])
    installs = {"v2": _NewInstall("v2"), "v3": _NewInstall("v3")}
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: stamp[0] != "v1",
                                replace=lambda: pytest.fail("no exec in place here"),
                                start_backend=lambda: (i.backend() if (i := installs.get(stamp[0])) else None))
    replies = []

    def client():
        with open(from_server, "rb") as answers, open(from_client, "wb", buffering=0) as requests:
            def ask(**message):
                requests.write(_line(**message))
                replies.append(json.loads(answers.readline()))

            ask(id=0, method="initialize", params={
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            requests.write(_line(method="notifications/initialized"))
            ask(id="L", method="subscriptions/listen", params={})
            stamp[0] = "v2"
            ask(id=1, method="tools/call", params={"name": "list_repos", "arguments": {}})
            stamp[0] = "v2b"
            ask(id=3, method="tools/call", params={"name": "list_repos", "arguments": {}})
            stamp[0] = "v3"
            ask(id=2, method="tools/call", params={"name": "list_repos", "arguments": {}})
            requests.close()
            replies.extend(json.loads(rest) for rest in answers)     # nothing more, to the end

    _serve(conn, client)
    assert [(r.get("id"), r.get("result", {}).get("from")) for r in replies] == [
        (0, "in-process"), (None, None), (1, "v2"), (3, "v2"), (2, "v3")]
    replayed = [(m.get("id"), m.get("method")) for m in installs["v2"].got]
    assert replayed == [(mcp_stdio._INIT_ID, "initialize"), (None, "notifications/initialized"),
                        ("L", "subscriptions/listen"), (1, "tools/call"), (3, "tools/call")]
    assert not installs["v2"].thread.is_alive() and not installs["v3"].thread.is_alive()


def test_the_new_install_is_started_as_its_own_process_and_serves(monkeypatch, pipes):
    """The start itself, with a stand-in for the installed brindle: a process of
    its own on pipes, ended by the client going away."""
    to_server, to_client, from_client, from_server = pipes
    stand_in = ("import json, os, sys\n"
                "for raw in sys.stdin.buffer:\n"
                "    m = json.loads(raw)\n"
                "    if 'id' in m and 'method' in m:\n"
                "        result = {'pid': os.getpid(), 'mark': os.environ.get(sys.argv[1])}\n"
                "        sys.stdout.buffer.write(json.dumps({'jsonrpc': '2.0', 'id': m['id'],\n"
                "                                            'result': result}).encode() + b'\\n')\n"
                "        sys.stdout.buffer.flush()\n")
    monkeypatch.setattr(upgrade, "ready_install",
                        lambda args, ready: [sys.executable, "-c", stand_in, mcp_stdio.BACKEND_ENV])
    changed = [False]
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: changed[0],
                                replace=lambda: pytest.fail("no exec in place here"))
    replies = []

    def client():
        with open(from_server, "rb") as answers, open(from_client, "wb", buffering=0) as requests:
            changed[0] = True
            requests.write(_line(id=1, method="tools/list"))
            replies.append(json.loads(answers.readline()))
            requests.close()
            replies.extend(json.loads(rest) for rest in answers)

    _serve(conn, client)
    assert len(replies) == 1 and replies[0]["id"] == 1
    assert replies[0]["result"]["pid"] not in (None, os.getpid())
    assert replies[0]["result"]["mark"]     # it knows it's a backend: it won't start one of its own


def test_a_backend_never_starts_a_backend_of_its_own(monkeypatch, pipes):
    """The server a backend runs (marked by start_successor) leaves the move
    to each new install to the server in front of it: it serves on, and
    nothing it starts carries the mark."""
    to_server, to_client, from_client, from_server = pipes
    monkeypatch.setenv(mcp_stdio.BACKEND_ENV, "1")
    backend = mcp_stdio.take_backend_mark()
    assert backend and mcp_stdio.BACKEND_ENV not in os.environ
    monkeypatch.setattr(upgrade.install, "changed", lambda: True)
    started, replies = [], []
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=mcp_server._reload_policy(backend),
                                replace=lambda: pytest.fail("no exec in place here"),
                                start_backend=lambda: started.append(1))

    def client():
        with open(from_server, "rb") as answers, open(from_client, "wb", buffering=0) as requests:
            requests.write(_line(id=1, method="tools/list"))
            replies.append(json.loads(answers.readline()))

    _serve(conn, client)
    assert replies[0]["result"]["from"] == "in-process" and started == []


@pytest.mark.parametrize("install", [
    pytest.param(dict(keeps_output=True), id="keeps-its-output-open"),
    pytest.param(dict(dies_after=1), id="dies-while-serving", marks=pytest.mark.variant(
        "a backend that dies must end this connection (the client sees a server gone), not leave it waiting")),
])
def test_a_backend_that_wont_end_or_dies_doesnt_keep_this_server(monkeypatch, pipes, install):
    """The client gone, a backend that keeps its output open is no longer
    waited for after BACKEND_DRAIN (it is left, not ended); one that dies
    while serving ends the connection. Either way this server returns."""
    to_server, to_client, from_client, from_server = pipes
    monkeypatch.setattr(mcp_stdio, "BACKEND_DRAIN", 0.2)
    new = _NewInstall("v2", **install)
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: True,
                                replace=lambda: pytest.fail("no exec in place here"),
                                start_backend=new.backend)
    replies = []

    def client():
        with open(from_server, "rb") as answers, open(from_client, "wb", buffering=0) as requests:
            requests.write(_line(id=1, method="tools/list"))
            replies.append(json.loads(answers.readline()))
            if not new.dies_after:
                requests.close()
            replies.extend(json.loads(rest) for rest in answers)

    try:
        _serve(conn, client)
    finally:
        new.end()
    assert [(r["id"], r["result"]["from"]) for r in replies] == [(1, "v2")]
