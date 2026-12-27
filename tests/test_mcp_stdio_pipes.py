"""The MCP server's stdio where pipes can't be waited on with select, as on
Windows: over real OS pipes, with that wait made to fail on every platform."""

import json
import os
import select
import threading
from types import SimpleNamespace

import anyio
import mcp_types
import pytest
from mcp.shared.message import SessionMessage

from brindle import mcp_server, mcp_stdio, upgrade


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


def _talk(conn, run, client) -> None:
    """Serve ``conn`` while ``client`` talks to it from a thread. The server's
    ends are closed when it ends, however it does, so the client ends too."""
    thread = threading.Thread(target=client)
    thread.start()
    try:
        anyio.run(conn.serve, run)
    finally:
        os.close(conn.in_fd)
        os.close(conn.out_fd)
        thread.join()


@pytest.mark.variant("a changed install whose new server can't start (its check fails) leaves this one serving")
def test_a_client_is_answered(db, monkeypatch, pipes):
    """An initialize and a tool call, though the install changed: with no exec
    in place the new install is started beside this server, and when it can't
    be (it fails its check) this server goes on serving."""
    monkeypatch.setattr(upgrade, "preload", lambda: None)
    monkeypatch.setattr(mcp_server, "_caller", lambda db: (None, SimpleNamespace(repo_root="/repo")))
    to_server, to_client, from_client, from_server = pipes
    replaced, started, answers = [], [], []
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: True,
                                replace=lambda: replaced.append(1) or False,
                                start_backend=lambda: started.append(1))

    def client():
        with open(from_server, "rb") as replies, open(from_client, "wb", buffering=0) as requests:
            requests.write(_line(id=0, method="initialize", params={
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}))
            answers.append(replies.readline())
            if answers[0]:
                requests.write(_line(method="notifications/initialized")
                               + _line(id=1, method="tools/call", params={"name": "list_repos", "arguments": {}}))
                answers.append(replies.readline())

    _talk(conn, mcp_server._run_server, client)
    hello, called = map(json.loads, answers)
    assert hello["id"] == 0 and hello["result"]["serverInfo"]["name"] == "brindle"
    assert called["id"] == 1 and called["result"]["content"] and not called["result"].get("isError")
    assert replaced == [] and started == [1]    # tried once; not again until the install changes again


@pytest.mark.variant("a blocked write stalls the loop, so the cancel is read only after the response settled as sent")
@pytest.mark.parametrize("tool", ["recover", "switch", "review"])
def test_a_cancel_is_read_while_a_response_waits_for_a_slow_client(pipes, db, monkeypatch, tool, repo):
    from brindle import plans, pr_review, supervisor_recovery
    from brindle.db import Agent, Workspace

    path = str(repo) if tool == "review" else "/repo"
    db.add_workspace(Workspace("ws", path, "main", "main", "main", None, path, None, "", 0))
    db.add_agent(Agent("boss", "ws", "supervisor", "codex", None, "interactive", "idle", "%1", None, 0))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    with db.tx() as c:
        mid = plans._queue_message(c, "boss", plans.OFFER_NO, plan_id=None)
    to_server, to_client, from_client, from_server = pipes
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: False, replace=lambda: False)
    settled, done, got = [], threading.Event(), []
    detached = []
    if tool == "review":
        monkeypatch.setattr(pr_review, "run_reviewer", detached.append)
    if tool == "switch":
        monkeypatch.setattr("brindle.session_switch.targets", lambda *_: [
            {"provider": "claude", "available": True, "per_token": False, "billing_revision": "free"}])
        monkeypatch.setattr("brindle.spawn.orphan", detached.append)

    async def run(recv, send):
        async with recv, send:
            async for message in recv:
                if isinstance(message.message, mcp_types.JSONRPCRequest):
                    token = mcp_server._reply_to.set(1)
                    try:
                        if tool == "review":
                            reply = await mcp_server.review_pr(base="HEAD")
                        elif tool == "switch":
                            reply = await mcp_server.switch_provider("claude")
                        else:
                            reply = supervisor_recovery.recover_plan_delivery()
                    finally:
                        mcp_server._reply_to.reset(token)
                    def settle(written):
                        if callback:
                            callback(written)
                        settled.append(written)
                        done.set()

                    callback = mcp_stdio._after.get("1")
                    assert callback is not None
                    mcp_stdio.after_reply(1, settle)
                    await send.send(SessionMessage(mcp_types.JSONRPCResponse(
                        jsonrpc="2.0", id=1, result={"reply": reply, "text": "x" * 2**20})))  # more than any pipe holds

    def client():
        with open(from_server, "rb", buffering=0) as replies, open(from_client, "wb", buffering=0) as requests:
            requests.write(_line(id=1, method="tools/list"))
            got.append(replies.read(1))     # the response is being written
            requests.write(_line(method="notifications/cancelled", params={"requestId": 1}))
            done.wait(30)       # bounds a server whose blocked write never reads the cancel
            while not got[-1].endswith(b"\n") and (chunk := replies.read(65536)):
                got.append(chunk)

    _talk(conn, run, client)
    mcp_stdio.drain_settlements()
    assert settled == [False]
    assert not detached
    assert not db.message_delivered(mid)
    assert json.loads(supervisor_recovery.recover_plan_delivery())["messages"] == [plans.OFFER_NO]
    assert len(json.loads(b"".join(got))["result"]["text"]) == 2**20     # and the frame isn't cut


def test_a_read_interrupted_by_a_wake_loses_nothing(pipes):
    to_server, to_client, from_client, from_server = pipes
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda reloaded: False, replace=lambda: False)

    async def scenario():
        conn.wake()
        assert await conn._next_line(waiting=False) is None     # its read is still waiting on the pipe
        conn._wake = anyio.Event()
        os.write(from_client, b"a\nb\n")
        os.close(from_client)
        return [await conn._next_line(waiting=False) for _ in range(3)]

    assert anyio.run(scenario) == [b"a\n", b"b\n", b""]
    for fd in (to_server, to_client, from_server):
        os.close(fd)
