from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import anyio
import pytest
from starlette.requests import Request

from brindle import jobs, jobs_executor, mcp_server, mcp_stdio, upgrade
from brindle.daemon import auth, peer, routes_jobs
from brindle.db import Agent, DB, Workspace
from test_mcp_stale_engine import INIT, _send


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


async def _read_answers(fd: int, until_id: int, limit_seconds: float = 5.0) -> list[dict]:
    got: list[dict] = []
    buf = b""
    with anyio.fail_after(limit_seconds):
        while until_id not in [r.get("id") for r in got]:
            await anyio.wait_readable(fd)
            chunk = os.read(fd, 65536)
            if not chunk:
                raise AssertionError(f"MCP transport reached EOF before answering request {until_id}")
            *lines, buf = (buf + chunk).split(b"\n")
            got.extend(json.loads(line) for line in lines if line)
    return got


def test_reserve_acknowledge_and_deduplicate_job_through_mcp(db, tmp_path, monkeypatch):
    now = time.time()
    ws = Workspace("ws-mcp", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-mcp", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    intruder = Agent("w-other", ws.id, "developer", "claude", None, "assign", "processing", "%2", None, now)
    db.add_agent(worker)
    db.add_agent(intruder)

    # Fake Task-1 executor admit/launch interfaces against skeleton signatures.
    admitted: list[tuple[str, tuple[str, ...], str | None]] = []
    launched: list[str] = []

    def fake_authorize(db_conn, agent, workspace, argv, cwd=None, *, approval_id=None):
        argv_tuple = tuple(str(x) for x in argv)
        admitted.append((agent.id, argv_tuple, cwd))
        if argv_tuple and argv_tuple[0] == "forbidden-cmd":
            return jobs_executor.AdmissionResult(
                allowed=False,
                reason="command denied by policy",
                policy_digest="pol-denied",
            )
        env = jobs_executor.JobEnvironment(
            cwd=str(tmp_path),
            relative_cwd=cwd or ".",
            executable=argv_tuple[0],
            argv=argv_tuple,
            env={"PATH": "/usr/bin:/bin"},
            toolchain_group="python",
            policy_digest="pol-ok",
            redacted_display=" ".join(argv_tuple),
        )
        sandbox = jobs_executor.SandboxPolicy(
            provider=agent.provider,
            platform="darwin",
            worktree_root=workspace.path,
        )
        return jobs_executor.AdmissionResult(
            allowed=True,
            policy_digest="pol-ok",
            environment=env,
            sandbox=sandbox,
        )

    def fake_launch(db_conn, job, admission, *, spool_dir=None):
        launched.append(job.id)
        log_file = tmp_path / f"{job.id}.log"
        log_file.write_text("\x1b[32mtests/test_sample.py::test_ok PASSED [100%]\x1b[0m\n", encoding="utf-8")
        wrapper_file = tmp_path / f"{job.id}.wrapper.json"
        wrapper_file.write_text("{}", encoding="utf-8")
        return jobs_executor.LaunchedProcess(
            wrapper_id=f"wrap-{job.id}",
            wrapper_state_path=str(wrapper_file),
            pid=41001,
            pgid=41001,
            process_created_at=now,
            boot_id="boot-mcp",
            log_path=str(log_file),
            log_inode=log_file.stat().st_ino,
            started_at=now,
        )

    monkeypatch.setattr(jobs_executor, "authorize_job_launch", fake_authorize)
    monkeypatch.setattr(jobs_executor, "launch_confined_job", fake_launch)

    # 1. Verify caller ownership at the real daemon route via Unix-socket peer PID binding.
    assert auth._hold_route(f"{routes_jobs.PREFIX}/reserve")
    assert auth._hold_route(f"{routes_jobs.PREFIX}/job-1/receipt")
    assert auth._hold_route(f"{routes_jobs.PREFIX}/job-1")
    assert not auth._hold_route(f"{routes_jobs.PREFIX}/job-1/kill")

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

    # Verify daemon reserve, receipt settlement (cancel), and status route enforcement.
    route_reserve_body = json.dumps({
        "owner_agent_id": worker.id,
        "argv": ["pytest", "-q"],
        "cwd": ".",
        "request_key": "route-cancelled",
    }).encode("utf-8")

    async def receive_route_reserve():
        return {"type": "http.request", "body": route_reserve_body, "more_body": False}

    route_reserve_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"{routes_jobs.PREFIX}/reserve",
            "headers": [(b"content-type", b"application/json")],
            peer.PEER_PID: 1001,
        },
        receive_route_reserve,
    )
    route_reserve_resp = anyio.run(routes_jobs.reserve_job_route, route_reserve_req)
    assert route_reserve_resp.status_code == 200
    route_reserved_id = json.loads(route_reserve_resp.body)["job_id"]

    settle_cancel_body = json.dumps({"owner_agent_id": worker.id, "written": False}).encode("utf-8")

    async def receive_settle_cancel():
        return {"type": "http.request", "body": settle_cancel_body, "more_body": False}

    settle_cancel_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"{routes_jobs.PREFIX}/{route_reserved_id}/receipt",
            "path_params": {"job_id": route_reserved_id},
            "headers": [(b"content-type", b"application/json")],
            peer.PEER_PID: 1001,
        },
        receive_settle_cancel,
    )
    settle_cancel_resp = anyio.run(routes_jobs.settle_job_receipt_route, settle_cancel_req)
    assert settle_cancel_resp.status_code == 200
    assert json.loads(settle_cancel_resp.body)["lifecycle"] == jobs.JobLifecycle.ABANDONED.value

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
    call_conflict = {
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-vv"], "cwd": ".", "request_key": "acked-call"},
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
                    with anyio.fail_after(15.0):
                        _send(from_client, INIT, {"method": "notifications/initialized"})
                        await _read_answers(from_server, 0)

                        filled = _fill_pipe(to_client)
                        _send(from_client, call_cancelled)
                        await anyio.to_thread.run_sync(cancel_while_blocked, from_client, from_server, filled)

                        settled.clear()
                        _send(from_client, call_acked)
                        ans_acked = await _read_answers(from_server, 2)
                        replies[2] = next(r for r in ans_acked if r.get("id") == 2)
                        assert await anyio.to_thread.run_sync(settled.wait, 5.0)

                        _send(from_client, call_repeat)
                        ans_repeat = await _read_answers(from_server, 3)
                        replies[3] = next(r for r in ans_repeat if r.get("id") == 3)

                        _send(from_client, call_conflict)
                        ans_conflict = await _read_answers(from_server, 4)
                        replies[4] = next(r for r in ans_conflict if r.get("id") == 4)

                        acked_id = json.loads(replies[2]["result"]["content"][0]["text"])["job_id"]
                        call_status = {
                            "id": 5,
                            "method": "tools/call",
                            "params": {
                                "name": "job_status",
                                "arguments": {"job_id": acked_id, "tail_lines": 10},
                            },
                        }
                        _send(from_client, call_status)
                        ans_status = await _read_answers(from_server, 5)
                        replies[5] = next(r for r in ans_status if r.get("id") == 5)
                finally:
                    try:
                        os.close(from_client)
                    except OSError:
                        pass
                    tg.cancel_scope.cancel()
        finally:
            for fd in (from_server, to_server, to_client):
                try:
                    os.close(fd)
                except OSError:
                    pass

    anyio.run(run_transport)

    assert not replies[2].get("result", {}).get("isError")
    assert not replies[3].get("result", {}).get("isError")
    assert replies[4].get("result", {}).get("isError")
    assert not replies[5].get("result", {}).get("isError")
    text_2 = replies[2]["result"]["content"][0]["text"]
    text_3 = replies[3]["result"]["content"][0]["text"]
    assert text_2 and text_2 == text_3

    fresh_db = DB()
    try:
        cancelled_row = jobs.get_job_by_request_key(fresh_db, worker.id, "cancelled-call")
        assert cancelled_row is None or cancelled_row.lifecycle == jobs.JobLifecycle.ABANDONED.value
        acked_row = jobs.get_job_by_request_key(fresh_db, worker.id, "acked-call")
        assert acked_row is not None
        assert acked_row.id in text_2
        assert acked_row.lifecycle == jobs.JobLifecycle.RUNNING.value
        assert acked_row.pid == 41001 and acked_row.pgid == 41001
        assert dispatched == [acked_row.id]
        assert launched == [acked_row.id]
        assert len(admitted) == 1

        status = jobs.get_job_status(fresh_db, worker.id, acked_row.id)
        assert status["job_id"] == acked_row.id
        assert "tests/test_sample.py::test_ok PASSED [100%]" in status["output_tail"]
        assert "\x1b" not in status["output_tail"]
        mcp_status = json.loads(replies[5]["result"]["content"][0]["text"])
        assert mcp_status["job_id"] == acked_row.id
        assert mcp_status["output_tail"] == status["output_tail"]

        with pytest.raises(PermissionError):
            jobs.get_job_status(fresh_db, intruder.id, acked_row.id)

        # Daemon status route enforces caller ownership and serves status to the owner.
        forged_status_req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": f"{routes_jobs.PREFIX}/{acked_row.id}",
                "path_params": {"job_id": acked_row.id},
                "query_string": f"caller_agent_id={worker.id}".encode("utf-8"),
                "headers": [],
                peer.PEER_PID: 2002,
            }
        )
        assert anyio.run(routes_jobs.job_status_route, forged_status_req).status_code == 403

        ok_status_req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": f"{routes_jobs.PREFIX}/{acked_row.id}",
                "path_params": {"job_id": acked_row.id},
                "query_string": b"tail_lines=5",
                "headers": [],
                peer.PEER_PID: 1001,
            }
        )
        ok_status_resp = anyio.run(routes_jobs.job_status_route, ok_status_req)
        assert ok_status_resp.status_code == 200
        assert json.loads(ok_status_resp.body)["job_id"] == acked_row.id

        # Bounded reservation lifetime and refused launch owner notification.
        stale_job, created_stale = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="stale-reservation",
            now=now,
        )
        assert created_stale
        expired = jobs.expire_stale_reservations(fresh_db, now=now + jobs.RESERVATION_TTL_SECONDS + 1.0)
        assert [j.id for j in expired] == [stale_job.id]
        with pytest.raises(ValueError):
            jobs.acknowledge_job_receipt(
                fresh_db,
                stale_job.id,
                owner_agent_id=worker.id,
                now=now + jobs.RESERVATION_TTL_SECONDS + 2.0,
            )

        before_inbox = fresh_db.pending_count(worker.id)
        refused_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["forbidden-cmd"],
            request_key="refused-call",
            now=now,
        )
        refused_settled = jobs.acknowledge_job_receipt(
            fresh_db,
            refused_job.id,
            owner_agent_id=worker.id,
            now=now + 1.0,
        )
        assert refused_settled.lifecycle == jobs.JobLifecycle.REFUSED.value
        assert fresh_db.pending_count(worker.id) == before_inbox + 1
    finally:
        fresh_db.conn.close()
