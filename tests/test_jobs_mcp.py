from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import anyio
import pytest
from starlette.requests import Request

from brindle import jobs, mcp_server, mcp_stdio, upgrade
from brindle.daemon import peer, routes_jobs
from brindle.db import Agent, DB, Workspace
from test_mcp_stale_engine import INIT, _answers, _send


def _fill_pipe(fd: int) -> int:
    os.set_blocking(fd, False)
    filled = 0
    for size in (65536, 4096, 512, 1):
        while True:
            try:
                filled += os.write(fd, b" " * size)
            except BlockingIOError:
                break
    os.set_blocking(fd, True)
    return filled


@pytest.mark.xfail(strict=True, reason="task 2")
def test_reserve_acknowledge_and_deduplicate_job_through_mcp(db, tmp_path, monkeypatch):
    now = time.time()
    ws = Workspace("ws-mcp", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-mcp", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    intruder = Agent("w-other", ws.id, "developer", "claude", None, "assign", "processing", "%2", None, now)
    db.add_agent(worker)
    db.add_agent(intruder)

    # 1. Verify caller ownership at the real daemon route via Unix-socket peer PID binding.
    monkeypatch.setattr(peer, "caller_agents", lambda pid: [worker.id] if pid == 1001 else [intruder.id])
    forged_body = json.dumps({
        "owner_agent_id": worker.id,
        "argv": ["pytest", "-q"],
        "cwd": ".",
        "request_key": "forged-call",
    }).encode("utf-8")

    async def receive_forged():
        return {"type": "http.request", "body": forged_body, "more_body": False}

    forged_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"{routes_jobs.PREFIX}/reserve",
            "headers": [(b"content-type", b"application/json")],
            peer.PEER_PID: 2002,
        },
        receive_forged,
    )
    forged_resp = anyio.run(routes_jobs.reserve_job_route, forged_req)
    assert forged_resp.status_code == 403
    assert jobs.get_job_by_request_key(db, worker.id, "forged-call") is None

    verified_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"{routes_jobs.PREFIX}/reserve",
            "headers": [],
            peer.PEER_PID: 1001,
        }
    )
    assert routes_jobs.verify_job_caller(verified_req, db, worker.id).id == worker.id

    # 2. Through the real MCP stdio transport: block receipt writing on call 1, cancel it,
    # then complete call 2 and repeat its request_key on call 3. Only call 2 starts, once.
    monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
    monkeypatch.setattr(upgrade, "preload", lambda: None)
    monkeypatch.setattr(upgrade, "install", SimpleNamespace(changed=lambda: False))
    monkeypatch.delenv(mcp_stdio.HANDOVER_ENV, raising=False)

    registered = threading.Event()
    settled = threading.Event()
    dispatched: list[str] = []
    real_after_reply = mcp_stdio.after_reply
    real_start_reserved = jobs.start_reserved_job

    def tracked_after_reply(rid, settle):
        def wrapped(written: bool) -> None:
            try:
                settle(written)
            finally:
                settled.set()

        ok = real_after_reply(rid, wrapped)
        registered.set()
        return ok

    monkeypatch.setattr(mcp_stdio, "after_reply", tracked_after_reply)
    monkeypatch.setattr(
        jobs,
        "start_reserved_job",
        lambda d, jid, **kw: dispatched.append(jid) or real_start_reserved(d, jid, **kw),
    )

    call_cancelled = {
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "cancelled-call"},
        },
    }
    cancel_msg = {"method": "notifications/cancelled", "params": {"requestId": 1}}
    call_acked = {
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "acked-call"},
        },
    }
    call_repeat = {
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "acked-call"},
        },
    }

    def cancel_while_blocked(from_client: int, from_server: int, filled: int) -> None:
        try:
            assert registered.wait(5.0), "run_job did not register an after_reply callback"
            # While the receipt is still unwritten in the full pipe, nothing may start.
            assert dispatched == []
            _send(from_client, cancel_msg)
            assert settled.wait(5.0), "after_reply callback did not settle on cancellation"
        finally:
            while filled:
                chunk = os.read(from_server, filled)
                if not chunk:
                    break
                filled -= len(chunk)

    replies: dict[int, dict] = {}

    async def run_transport():
        to_server, from_client = os.pipe()
        from_server, to_client = os.pipe()
        conn = mcp_stdio.Connection(
            to_server,
            to_client,
            wants_reload=lambda reloaded: False,
            replace=lambda: False,
        )
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(conn.serve, mcp_server._run_server)
                try:
                    _send(from_client, INIT, {"method": "notifications/initialized"})
                    await _answers(from_server, 0)

                    filled = _fill_pipe(to_client)
                    _send(from_client, call_cancelled)
                    await anyio.to_thread.run_sync(cancel_while_blocked, from_client, from_server, filled)

                    settled.clear()
                    _send(from_client, call_acked)
                    ans_acked = await _answers(from_server, 2)
                    replies[2] = next(r for r in ans_acked if r.get("id") == 2)
                    assert await anyio.to_thread.run_sync(settled.wait, 5.0)

                    _send(from_client, call_repeat)
                    ans_repeat = await _answers(from_server, 3)
                    replies[3] = next(r for r in ans_repeat if r.get("id") == 3)
                finally:
                    os.close(from_client)
        finally:
            os.close(from_server)

    anyio.run(run_transport)

    assert not replies[2].get("result", {}).get("isError")
    assert not replies[3].get("result", {}).get("isError")
    text_2 = replies[2]["result"]["content"][0]["text"]
    text_3 = replies[3]["result"]["content"][0]["text"]
    assert text_2 and text_2 == text_3

    fresh_db = DB()
    cancelled_row = jobs.get_job_by_request_key(fresh_db, worker.id, "cancelled-call")
    assert cancelled_row is None or cancelled_row.lifecycle == jobs.JobLifecycle.ABANDONED.value
    acked_row = jobs.get_job_by_request_key(fresh_db, worker.id, "acked-call")
    assert acked_row is not None
    assert acked_row.id in text_2
    assert dispatched == [acked_row.id]
    status = jobs.get_job_status(fresh_db, worker.id, acked_row.id)
    assert status["job_id"] == acked_row.id
