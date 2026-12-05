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

from brindle import mcp_stdio, upgrade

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
    is sent and answers each request with its name, until its input ends."""

    def __init__(self, name: str) -> None:
        self.name, self.got = name, []
        self._in, self._to_it = os.pipe()
        self._from_it, self._out = os.pipe()
        self.thread = threading.Thread(target=self._serve)
        self.thread.start()

    def _serve(self) -> None:
        with open(self._in, "rb") as requests, open(self._out, "wb", buffering=0) as answers:
            for raw in requests:
                message = json.loads(raw)
                self.got.append(message)
                if "id" in message and "method" in message:
                    answers.write(_answer(message, self.name))

    def backend(self) -> mcp_stdio.Backend:
        def wait():
            self.thread.join()
            os.close(self._from_it)

        return mcp_stdio.Backend(self._to_it, self._from_it, lambda: os.close(self._to_it), wait)


def _serve(conn, client) -> None:
    thread = threading.Thread(target=client)
    thread.start()
    try:
        anyio.run(conn.serve, _in_process)
    finally:
        os.close(conn.in_fd)
        os.close(conn.out_fd)
        thread.join()


def test_each_update_moves_the_client_onto_the_newest_install_with_its_session(monkeypatch, pipes):
    """Two updates under one client: each time, once idle, the new install is
    started and given the client's session (its initialize, answered to
    nobody, and its open listen, whose acknowledgement the client already
    has), then the request that found it; the install it replaces is closed,
    so one process stands between the client and the newest install."""
    to_server, to_client, from_client, from_server = pipes
    stamp = ["v1"]
    monkeypatch.setattr(upgrade, "stamp", lambda: stamp[0])
    installs = {"v2": _NewInstall("v2"), "v3": _NewInstall("v3")}
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: stamp[0] != "v1",
                                replace=lambda: pytest.fail("no exec in place here"),
                                start_backend=lambda: installs[stamp[0]].backend())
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
            stamp[0] = "v3"
            ask(id=2, method="tools/call", params={"name": "list_repos", "arguments": {}})
            requests.close()
            replies.extend(json.loads(rest) for rest in answers)     # nothing more, to the end

    _serve(conn, client)
    assert [(r.get("id"), r.get("result", {}).get("from")) for r in replies] == [
        (0, "in-process"), (None, None), (1, "v2"), (2, "v3")]
    replayed = [(m.get("id"), m.get("method")) for m in installs["v2"].got]
    assert replayed == [(mcp_stdio._INIT_ID, "initialize"), (None, "notifications/initialized"),
                        ("L", "subscriptions/listen"), (1, "tools/call")]
    assert not installs["v2"].thread.is_alive() and not installs["v3"].thread.is_alive()


def test_the_new_install_is_started_as_its_own_process_and_serves(monkeypatch, pipes):
    """The start itself, with a stand-in for the installed brindle: a process of
    its own on pipes, ended by the client going away."""
    to_server, to_client, from_client, from_server = pipes
    stand_in = ("import json, os, sys\n"
                "for raw in sys.stdin.buffer:\n"
                "    m = json.loads(raw)\n"
                "    if 'id' in m and 'method' in m:\n"
                "        sys.stdout.buffer.write(json.dumps({'jsonrpc': '2.0', 'id': m['id'],\n"
                "                                            'result': {'pid': os.getpid()}}).encode() + b'\\n')\n"
                "        sys.stdout.buffer.flush()\n")
    monkeypatch.setattr(upgrade, "ready_install", lambda args, ready: [sys.executable, "-c", stand_in])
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
