from __future__ import annotations

import asyncio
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
            # Read in a thread: Windows can't wait on a pipe (anyio's wait takes only sockets there).
            reading = mcp_stdio._in_thread(os.read, fd, 65536)
            await asyncio.wait({reading})
            chunk = reading.result()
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

    block_next_launch = [False]
    executor_blocked_enter = threading.Event()
    executor_blocked_release = threading.Event()

    def fake_launch(db_conn, job, admission, *, spool_dir=None):
        if block_next_launch[0]:
            block_next_launch[0] = False
            executor_blocked_enter.set()
            assert executor_blocked_release.wait(5.0)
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

    # 2. Through the real MCP stdio transport and daemon Unix-socket guard/routes:
    # block receipt writing on call 1, cancel it, complete call 2 and repeat its request_key on call 3,
    # reject conflicting payload on call 4, query job_status on call 5, and verify overlapping same-key
    # calls 6 and 7 where call 6 is cancelled while blocked and call 7 delivers the receipt and launches
    # the shared job once.
    monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
    monkeypatch.setattr(upgrade, "preload", lambda: None)
    monkeypatch.setattr(upgrade, "install", SimpleNamespace(changed=lambda: False))
    monkeypatch.delenv(mcp_stdio.HANDOVER_ENV, raising=False)

    registered = threading.Event()
    overlap_both_registered = threading.Event()
    registered_ids: list[str] = []
    settled = threading.Event()
    settle_threads: list[str] = []
    daemon_routes_called: list[str] = []
    dispatched: list[str] = []
    real_after_reply = mcp_stdio.after_reply
    real_start_reserved = jobs.start_reserved_job
    real_settle_via_daemon = mcp_server._settle_job_receipt_via_daemon

    from starlette.applications import Starlette
    from starlette.routing import Route

    from brindle.daemon import holds, lifecycle

    daemon_app = auth.Guard(
        Starlette(
            routes=[
                Route(f"{routes_jobs.PREFIX}/reserve", routes_jobs.reserve_job_route, methods=["POST"]),
                Route(f"{routes_jobs.PREFIX}/{{job_id}}/receipt", routes_jobs.settle_job_receipt_route, methods=["POST"]),
                Route(f"{routes_jobs.PREFIX}/{{job_id}}", routes_jobs.job_status_route, methods=["GET"]),
            ]
        ),
        "daemon-test-token",
    )

    class _JobSocketConn:
        pid = 1001
        paths: list[str] = []

        def __init__(self, path: str, limit: float) -> None:
            self.path = path
            self.reply = SimpleNamespace(status=500, read=lambda: b"{}")

        def request(self, method: str, url: str, body: str | None = None, headers: dict | None = None) -> None:
            import asyncio

            _JobSocketConn.paths.append(self.path)
            path_only, _, query_str = url.partition("?")
            if path_only.endswith("/reserve"):
                daemon_routes_called.append("reserve")
            elif path_only.endswith("/receipt"):
                daemon_routes_called.append("receipt")
            else:
                daemon_routes_called.append("status")
            raw_body = body.encode("utf-8") if isinstance(body, str) else (body or b"")
            sent: list[dict] = []

            async def receive():
                return {"type": "http.request", "body": raw_body, "more_body": False}

            async def send(message):
                sent.append(message)

            hdrs = [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in (headers or {}).items()]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path_only,
                "raw_path": path_only.encode("utf-8"),
                "query_string": query_str.encode("utf-8"),
                "root_path": "",
                "server": None,
                "client": None,
                "headers": hdrs,
                peer.PEER_PID: self.pid,
            }
            asyncio.run(daemon_app(scope, receive, send))
            status_code = sent[0]["status"]
            resp_bytes = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            self.reply = SimpleNamespace(status=status_code, read=lambda: resp_bytes)

        def getresponse(self):
            return self.reply

        def close(self) -> None:
            pass

    # Whatever transport this platform's clients use (a Unix socket, or TCP on Windows), the call goes here.
    monkeypatch.setattr(holds, "daemon_connection",
                        lambda seconds: _JobSocketConn(str(lifecycle.socket_path()), seconds))

    def tracked_after_reply(rid, settle):
        ok = real_after_reply(rid, settle)
        registered_ids.append(str(rid))
        registered.set()
        if {"6", "7"}.issubset(set(registered_ids)):
            overlap_both_registered.set()
        return ok

    block_next_settle = [False]
    settle_blocked_enter = threading.Event()
    settle_blocked_release = threading.Event()

    def tracked_settle_via_daemon(jid, oid, written, reason="cancelled_before_ack"):
        settle_threads.append(threading.current_thread().name)
        if block_next_settle[0]:
            block_next_settle[0] = False
            settle_blocked_enter.set()
            assert settle_blocked_release.wait(5.0)
        try:
            return real_settle_via_daemon(jid, oid, written, reason=reason)
        finally:
            settled.set()

    monkeypatch.setattr(mcp_stdio, "after_reply", tracked_after_reply)
    monkeypatch.setattr(mcp_server, "_settle_job_receipt_via_daemon", tracked_settle_via_daemon)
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
    call_overlap_1 = {
        "id": 6,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "overlap-call"},
        },
    }
    call_overlap_2 = {
        "id": 7,
        "method": "tools/call",
        "params": {
            "name": "run_job",
            "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "overlap-call"},
        },
    }
    cancel_overlap_1 = {"method": "notifications/cancelled", "params": {"requestId": 6}}

    def cancel_while_blocked(from_client: int, from_server: int, filled: int) -> None:
        try:
            if not registered.wait(5.0):
                left = filled
                while left:     # DIAG: what did the server answer?
                    left -= len(os.read(from_server, left))
                filled = 0
                raise AssertionError(f"DIAG filled={left} reply={os.read(from_server, 65536)!r} routes={daemon_routes_called}")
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

    def cancel_first_overlap_while_blocked(from_client: int, from_server: int, filled: int) -> None:
        try:
            assert overlap_both_registered.wait(5.0), "overlapping calls did not both register after_reply"
            settled.clear()
            _send(from_client, cancel_overlap_1)
            assert settled.wait(5.0), "first overlapping call did not settle on cancellation"
            check_db = DB()
            try:
                overlap_row = jobs.get_job_by_request_key(check_db, worker.id, "overlap-call")
                assert overlap_row is not None
                assert overlap_row.lifecycle == jobs.JobLifecycle.RESERVED.value
            finally:
                check_db.conn.close()
        finally:
            settled.clear()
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
                        await anyio.to_thread.run_sync(routes_jobs.drain_daemon_launches, 5.0)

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

                        filled_overlap = _fill_pipe(to_client)
                        _send(from_client, call_overlap_1, call_overlap_2)
                        await anyio.to_thread.run_sync(
                            cancel_first_overlap_while_blocked,
                            from_client,
                            from_server,
                            filled_overlap,
                        )
                        ans_overlap = await _read_answers(from_server, 7)
                        replies[7] = next(r for r in ans_overlap if r.get("id") == 7)
                        assert await anyio.to_thread.run_sync(settled.wait, 5.0)
                        await anyio.to_thread.run_sync(routes_jobs.drain_daemon_launches, 5.0)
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
    assert not replies[7].get("result", {}).get("isError")
    text_2 = replies[2]["result"]["content"][0]["text"]
    text_3 = replies[3]["result"]["content"][0]["text"]
    assert text_2 and text_2 == text_3
    assert {"reserve", "receipt", "status"}.issubset(set(daemon_routes_called))
    assert set(_JobSocketConn.paths) == {str(lifecycle.socket_path())}
    assert all(name.startswith("brindle-job-") for name in settle_threads)

    # Spoofed BRINDLE_AGENT_ID from another peer PID is rejected by the daemon route.
    _JobSocketConn.pid = 2002
    try:
        with pytest.raises(mcp_server.ToolError):
            anyio.run(lambda: mcp_server.run_job(["pytest", "-q"], "spoofed-mcp-call", cwd="."))
        with pytest.raises(mcp_server.ToolError):
            anyio.run(lambda: mcp_server.job_status("job-any"))
    finally:
        _JobSocketConn.pid = 1001

    fresh_db = DB()
    try:
        cancelled_row = jobs.get_job_by_request_key(fresh_db, worker.id, "cancelled-call")
        assert cancelled_row is None or cancelled_row.lifecycle == jobs.JobLifecycle.ABANDONED.value
        acked_row = jobs.get_job_by_request_key(fresh_db, worker.id, "acked-call")
        assert acked_row is not None
        assert acked_row.id in text_2
        assert acked_row.lifecycle == jobs.JobLifecycle.RUNNING.value
        assert acked_row.pid == 41001 and acked_row.pgid == 41001

        overlap_row = jobs.get_job_by_request_key(fresh_db, worker.id, "overlap-call")
        assert overlap_row is not None
        assert overlap_row.lifecycle == jobs.JobLifecycle.RUNNING.value
        assert dispatched == [acked_row.id, overlap_row.id]
        assert launched == [acked_row.id, overlap_row.id]
        assert len(admitted) == 2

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

        # 3. Fail closed when write confirmation is unavailable (direct tool call outside stdio transport).
        with pytest.raises(mcp_server.ToolError):
            anyio.run(
                lambda: mcp_server.run_job(
                    ["pytest", "-q"],
                    "unconfirmed-transport-call",
                    cwd=".",
                )
            )
        unconfirmed_row = jobs.get_job_by_request_key(fresh_db, worker.id, "unconfirmed-transport-call")
        assert unconfirmed_row is not None and unconfirmed_row.lifecycle == jobs.JobLifecycle.ABANDONED.value
        assert unconfirmed_row.id not in jobs._pending_argv

        # 4. Cancellation while the shielded reservation thread is blocked before commit still cleans up.
        entered_reserve = threading.Event()
        release_reserve = threading.Event()
        real_reserve_job = jobs.reserve_job

        def blocking_reserve_job(db_conn, owner_id, argv, **kw):
            if kw.get("request_key") == "blocked-before-commit":
                entered_reserve.set()
                assert release_reserve.wait(5.0)
            return real_reserve_job(db_conn, owner_id, argv, **kw)

        monkeypatch.setattr(jobs, "reserve_job", blocking_reserve_job)
        settled.clear()

        async def cancel_blocked_reservation():
            import asyncio

            task = asyncio.create_task(
                mcp_server.run_job(["pytest", "-q"], "blocked-before-commit", cwd=".")
            )
            assert await anyio.to_thread.run_sync(entered_reserve.wait, 5.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Only after run_job has raised CancelledError does the reservation thread commit.
            release_reserve.set()
            assert await anyio.to_thread.run_sync(settled.wait, 5.0)

        anyio.run(cancel_blocked_reservation)
        blocked_row = jobs.get_job_by_request_key(fresh_db, worker.id, "blocked-before-commit")
        assert blocked_row is not None and blocked_row.lifecycle == jobs.JobLifecycle.ABANDONED.value
        assert blocked_row.id not in jobs._pending_argv
        monkeypatch.setattr(jobs, "reserve_job", real_reserve_job)

        # 5. Closing stdin after reading a receipt while settlement is blocked before reaching the daemon
        # holds transport shutdown until the settlement POST completes, without waiting for the executor.
        serve_finished = threading.Event()
        drain_entered = threading.Event()
        call_eof_drain = {
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "run_job",
                "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "eof-drain-call"},
            },
        }

        async def run_eof_drain_transport():
            to_server, from_client = os.pipe()
            from_server, to_client = os.pipe()
            conn = mcp_stdio.Connection(
                to_server,
                to_client,
                wants_reload=lambda reloaded: False,
                replace=lambda: False,
            )
            real_conn_drain = conn._drain_settlements

            async def tracked_conn_drain() -> None:
                drain_entered.set()
                await real_conn_drain()

            conn._drain_settlements = tracked_conn_drain  # type: ignore[method-assign]

            async def run_conn():
                try:
                    await conn.serve(mcp_server._run_server)
                finally:
                    serve_finished.set()

            try:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(run_conn)
                    try:
                        with anyio.fail_after(15.0):
                            _send(from_client, INIT, {"method": "notifications/initialized"})
                            await _read_answers(from_server, 0)

                            settled.clear()
                            drain_entered.clear()
                            settle_blocked_enter.clear()
                            settle_blocked_release.clear()
                            executor_blocked_enter.clear()
                            executor_blocked_release.clear()
                            block_next_settle[0] = True
                            block_next_launch[0] = True

                            _send(from_client, call_eof_drain)
                            ans_eof = await _read_answers(from_server, 8)
                            replies[8] = next(r for r in ans_eof if r.get("id") == 8)
                            assert await anyio.to_thread.run_sync(settle_blocked_enter.wait, 5.0)

                            # Client closes stdin immediately after receiving receipt while settlement is blocked.
                            os.close(from_client)
                            from_client = -1

                            # Wait specifically for Connection.serve's normal EOF drain boundary while POST is blocked.
                            assert await anyio.to_thread.run_sync(drain_entered.wait, 5.0)
                            eof_row_before = jobs.get_job_by_request_key(fresh_db, worker.id, "eof-drain-call")
                            assert eof_row_before is not None and eof_row_before.receipt_state == "reserved"
                            assert not serve_finished.is_set()

                            # Release settlement POST while the daemon executor launch remains blocked.
                            settle_blocked_release.set()
                            assert await anyio.to_thread.run_sync(serve_finished.wait, 5.0)
                            assert await anyio.to_thread.run_sync(executor_blocked_enter.wait, 5.0)

                            eof_row_acked = jobs.get_job_by_request_key(fresh_db, worker.id, "eof-drain-call")
                            assert eof_row_acked is not None and eof_row_acked.receipt_state == "acknowledged"

                            # Now allow the daemon executor launch to finish.
                            executor_blocked_release.set()
                            await anyio.to_thread.run_sync(routes_jobs.drain_daemon_launches, 5.0)
                    finally:
                        settle_blocked_release.set()
                        executor_blocked_release.set()
            finally:
                for fd in (from_client, from_server, to_server, to_client):
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass

        anyio.run(run_eof_drain_transport)
        eof_row_final = jobs.get_job_by_request_key(fresh_db, worker.id, "eof-drain-call")
        assert eof_row_final is not None and eof_row_final.lifecycle == jobs.JobLifecycle.RUNNING.value

        # 6. Deterministic join vs. last-cancellation serialization and post-settlement argv guard.
        # (a) Duplicate joins before the last cancellation enters the serialized transition: job stays RESERVED and launches.
        join_race_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="join-on-last-cancel",
            now=now,
        )
        assert jobs._pending_receipts.get(join_race_job.id) == 1
        cancel_thread_ready = threading.Event()
        with jobs._pending_argv_lock:
            cancel_results: list[jobs.Job | None] = []

            def run_last_cancel():
                cancel_db = DB()
                try:
                    cancel_thread_ready.set()
                    cancel_results.append(jobs.abandon_job_reservation(cancel_db, join_race_job.id, now=now + 0.2))
                finally:
                    cancel_db.conn.close()

            cancel_thread = threading.Thread(target=run_last_cancel, daemon=True)
            cancel_thread.start()
            assert cancel_thread_ready.wait(5.0)
            dup_job, dup_created = jobs.reserve_job(
                fresh_db,
                worker.id,
                ["pytest", "-q"],
                request_key="join-on-last-cancel",
                now=now + 0.1,
            )
            assert not dup_created and dup_job.id == join_race_job.id
        cancel_thread.join(5.0)
        assert not cancel_thread.is_alive()
        assert cancel_results and cancel_results[0] is not None
        assert cancel_results[0].lifecycle == jobs.JobLifecycle.RESERVED.value
        assert join_race_job.id in jobs._pending_argv
        join_race_launched = jobs.acknowledge_job_receipt(
            fresh_db,
            join_race_job.id,
            owner_agent_id=worker.id,
            now=now + 0.3,
        )
        assert join_race_launched.lifecycle == jobs.JobLifecycle.RUNNING.value
        assert join_race_job.id not in jobs._pending_argv

        # (b) When the last cancellation is already committing ABANDONED, a concurrent duplicate cannot
        # slip in before commit or put argv back into _pending_argv.
        commit_race_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="join-while-abandon-committing",
            now=now,
        )
        in_abandon_commit = threading.Event()
        dup_attempted_lock = threading.Event()
        dup_acquired_lock = threading.Event()
        dup_outcomes: list[object] = []
        real_abandon_for_join = fresh_db.abandon_job_reservation_row
        real_argv_lock = jobs._pending_argv_lock
        dup_thread_ref: list[threading.Thread] = []

        class _ObservedLock:
            def __enter__(self):
                if dup_thread_ref and threading.current_thread() is dup_thread_ref[0]:
                    dup_attempted_lock.set()
                res = real_argv_lock.__enter__()
                if dup_thread_ref and threading.current_thread() is dup_thread_ref[0]:
                    dup_acquired_lock.set()
                return res

            def __exit__(self, *exc):
                return real_argv_lock.__exit__(*exc)

        def intercept_abandon_commit(jid: str, reason: str, ts_val: float):
            if jid == commit_race_job.id and not in_abandon_commit.is_set():
                in_abandon_commit.set()
                # Wait until the duplicate is actively attempting to acquire the reservation lock
                # while the conditional abandon update remains paused.
                assert dup_attempted_lock.wait(5.0)
                assert not dup_acquired_lock.is_set()
            return real_abandon_for_join(jid, reason, ts_val)

        def run_concurrent_dup():
            dup_db = DB()
            try:
                try:
                    res = jobs.reserve_job(
                        dup_db,
                        worker.id,
                        ["pytest", "-q"],
                        request_key="join-while-abandon-committing",
                        now=now + 0.1,
                    )
                    dup_outcomes.append(res)
                except ValueError as exc:
                    dup_outcomes.append(exc)
            finally:
                dup_db.conn.close()

        monkeypatch.setattr(jobs, "_pending_argv_lock", _ObservedLock())
        monkeypatch.setattr(fresh_db, "abandon_job_reservation_row", intercept_abandon_commit)
        dup_thread = threading.Thread(target=run_concurrent_dup, daemon=True)
        dup_thread_ref.append(dup_thread)
        abandon_thread = threading.Thread(
            target=lambda: jobs.abandon_job_reservation(fresh_db, commit_race_job.id, now=now + 0.2),
            daemon=True,
        )
        try:
            abandon_thread.start()
            assert in_abandon_commit.wait(5.0)
            dup_thread.start()
            abandon_thread.join(5.0)
            dup_thread.join(5.0)
        finally:
            monkeypatch.setattr(fresh_db, "abandon_job_reservation_row", real_abandon_for_join)
            monkeypatch.setattr(jobs, "_pending_argv_lock", real_argv_lock)
        assert len(dup_outcomes) == 1 and isinstance(dup_outcomes[0], ValueError)
        assert commit_race_job.id not in jobs._pending_argv

        # A duplicate call after settlement must never put argv back into _pending_argv.
        dup_after_settle, dup_after_created = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="join-on-last-cancel",
            now=now + 0.4,
        )
        assert not dup_after_created and dup_after_settle.id == join_race_job.id
        assert join_race_job.id not in jobs._pending_argv

        # 7. Settlement race paused just before conditional DB update preserves exact unredacted argv when
        # acknowledgment wins in that window, and lost argv fails closed with owner notification.
        race_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "--token=super-secret-token-123456", "-q"],
            request_key="settlement-race-call",
            now=now,
        )
        assert "super-secret-token-123456" not in race_job.command_display
        real_abandon_row = fresh_db.abandon_job_reservation_row
        ack_in_window_ran = False

        def ack_in_abandon_window(jid: str, reason: str, ts_val: float):
            nonlocal ack_in_window_ran
            if jid == race_job.id and not ack_in_window_ran:
                ack_in_window_ran = True
                # Acknowledge right before abandon_job_reservation_row executes its conditional UPDATE.
                _, won_ack = fresh_db.acknowledge_job_receipt_row(jid, ts_val)
                assert won_ack
            return real_abandon_row(jid, reason, ts_val)

        monkeypatch.setattr(fresh_db, "abandon_job_reservation_row", ack_in_abandon_window)
        jobs.abandon_job_reservation(fresh_db, race_job.id, now=now + 0.6)
        monkeypatch.setattr(fresh_db, "abandon_job_reservation_row", real_abandon_row)
        assert ack_in_window_ran
        assert race_job.id in jobs._pending_argv
        race_started = jobs.start_reserved_job(fresh_db, race_job.id, now=now + 0.7)
        assert race_started.lifecycle == jobs.JobLifecycle.RUNNING.value
        assert admitted[-1][1] == ("pytest", "--token=super-secret-token-123456", "-q")

        before_lost_inbox = fresh_db.pending_count(worker.id)
        lost_argv_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="lost-argv-call",
            now=now,
        )
        fresh_db.acknowledge_job_receipt_row(lost_argv_job.id, now + 0.5)
        jobs._pending_argv.pop(lost_argv_job.id, None)
        lost_outcome = jobs.start_reserved_job(fresh_db, lost_argv_job.id, now=now + 1.0)
        assert lost_outcome.lifecycle == jobs.JobLifecycle.FAILED.value
        assert lost_outcome.failure_reason == "launch_argv_unavailable"
        assert fresh_db.pending_count(worker.id) == before_lost_inbox + 1

        # 8. Daemon launch dispatch failures and recovery through real MCP transport and receipt route:
        # (a) Worker DB-open failure clears _launching_jobs tracking and preserves _pending_argv; a real
        # run_job repeat through the MCP transport (which receives needs_settlement=false) recovers and
        # dispatches launch via reserve_job_route.
        real_open_launch_db = routes_jobs._open_launch_db

        def broken_open_launch_db() -> DB:
            raise RuntimeError("launch db unavailable")

        call_db_open_1 = {
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "run_job",
                "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "dispatch-db-open-fail"},
            },
        }
        call_db_open_2 = {
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "run_job",
                "arguments": {"argv": ["pytest", "-q"], "cwd": ".", "request_key": "dispatch-db-open-fail"},
            },
        }

        async def run_db_open_recovery_transport():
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
                    with anyio.fail_after(15.0):
                        _send(from_client, INIT, {"method": "notifications/initialized"})
                        await _read_answers(from_server, 0)

                        monkeypatch.setattr(routes_jobs, "_open_launch_db", broken_open_launch_db)
                        try:
                            settled.clear()
                            _send(from_client, call_db_open_1)
                            ans_db1 = await _read_answers(from_server, 9)
                            replies[9] = next(r for r in ans_db1 if r.get("id") == 9)
                            assert await anyio.to_thread.run_sync(settled.wait, 5.0)
                            await anyio.to_thread.run_sync(routes_jobs.drain_daemon_launches, 5.0)

                            stuck_row = jobs.get_job_by_request_key(fresh_db, worker.id, "dispatch-db-open-fail")
                            assert stuck_row is not None
                            assert stuck_row.receipt_state == "acknowledged"
                            assert stuck_row.lifecycle == jobs.JobLifecycle.RESERVED.value
                            assert stuck_row.id not in routes_jobs._launching_jobs
                            assert stuck_row.id in jobs._pending_argv
                        finally:
                            monkeypatch.setattr(routes_jobs, "_open_launch_db", real_open_launch_db)

                        # Repeat run_job through real MCP transport; needs_settlement is false, yet reserve_job_route
                        # dispatches the pending launch so the job transitions to RUNNING.
                        _send(from_client, call_db_open_2)
                        ans_db2 = await _read_answers(from_server, 10)
                        replies[10] = next(r for r in ans_db2 if r.get("id") == 10)
                        await anyio.to_thread.run_sync(routes_jobs.drain_daemon_launches, 5.0)
                        os.close(from_client)
                        from_client = -1
            finally:
                monkeypatch.setattr(routes_jobs, "_open_launch_db", real_open_launch_db)
                for fd in (from_client, from_server, to_server, to_client):
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass

        anyio.run(run_db_open_recovery_transport)
        recovered_row = jobs.get_job_by_request_key(fresh_db, worker.id, "dispatch-db-open-fail")
        assert recovered_row is not None and recovered_row.lifecycle == jobs.JobLifecycle.RUNNING.value

        # (b) Pre-executor failure in start_reserved_job transitions the acknowledged job to FAILED,
        # clears tracking and _pending_argv, and notifies the owner through the receipt route.
        before_pre_exec_inbox = fresh_db.pending_count(worker.id)
        pre_exec_fail_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="dispatch-pre-exec-fail",
            now=now,
        )
        monkeypatch.setattr(
            jobs,
            "start_reserved_job",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unexpected pre-executor failure")),
        )
        try:
            payload_pre_fail = real_settle_via_daemon(pre_exec_fail_job.id, worker.id, True)
            assert payload_pre_fail["receipt_state"] == "acknowledged"
            routes_jobs.drain_daemon_launches(5.0)
        finally:
            monkeypatch.setattr(
                jobs,
                "start_reserved_job",
                lambda d, jid, **kw: dispatched.append(jid) or real_start_reserved(d, jid, **kw),
            )

        pre_exec_failed_row = fresh_db.get_job(pre_exec_fail_job.id)
        assert pre_exec_failed_row is not None and pre_exec_failed_row.lifecycle == jobs.JobLifecycle.FAILED.value
        assert pre_exec_failed_row.failure_reason is not None and pre_exec_failed_row.failure_reason.startswith(
            "launch_dispatch_failed:"
        )
        assert pre_exec_fail_job.id not in routes_jobs._launching_jobs
        assert pre_exec_fail_job.id not in jobs._pending_argv
        assert fresh_db.pending_count(worker.id) == before_pre_exec_inbox + 1

        # (c) Thread construction or Thread.start failure keeps dispatch ownership (_launching_jobs) through
        # failure settlement, then clears tracking, marks the job FAILED, and notifies the owner.
        before_thread_fail_inbox = fresh_db.pending_count(worker.id)
        thread_fail_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="dispatch-thread-start-fail",
            now=now,
        )
        real_new_launch_thread = routes_jobs._new_launch_thread
        real_fail_unlaunched = routes_jobs._fail_unlaunched_job
        ownership_held_during_fail: list[bool] = []

        class _BrokenStartThread:
            def is_alive(self) -> bool:
                return False

            def start(self) -> None:
                raise RuntimeError("cannot start launch thread")

        def tracked_fail_unlaunched(existing_db, jid, oid, exc):
            if jid == thread_fail_job.id:
                with routes_jobs._launches_lock:
                    ownership_held_during_fail.append(jid in routes_jobs._launching_jobs)
            return real_fail_unlaunched(existing_db, jid, oid, exc)

        monkeypatch.setattr(routes_jobs, "_new_launch_thread", lambda _target: _BrokenStartThread())
        monkeypatch.setattr(routes_jobs, "_fail_unlaunched_job", tracked_fail_unlaunched)
        try:
            payload_thread_fail = real_settle_via_daemon(thread_fail_job.id, worker.id, True)
            assert payload_thread_fail["lifecycle"] == jobs.JobLifecycle.FAILED.value
        finally:
            monkeypatch.setattr(routes_jobs, "_new_launch_thread", real_new_launch_thread)
            monkeypatch.setattr(routes_jobs, "_fail_unlaunched_job", real_fail_unlaunched)

        assert ownership_held_during_fail == [True]
        assert thread_fail_job.id not in routes_jobs._launching_jobs
        assert thread_fail_job.id not in jobs._pending_argv
        thread_failed_row = fresh_db.get_job(thread_fail_job.id)
        assert thread_failed_row is not None and thread_failed_row.lifecycle == jobs.JobLifecycle.FAILED.value
        assert thread_failed_row.failure_reason is not None and "cannot start launch thread" in thread_failed_row.failure_reason
        assert fresh_db.pending_count(worker.id) == before_thread_fail_inbox + 1

        # 9. Unavailable executor (NotImplementedError) is terminal and notifies the owner.
        def unimplemented_launch(*_a, **_kw):
            raise NotImplementedError("task 1: launch_confined_job")

        monkeypatch.setattr(jobs_executor, "launch_confined_job", unimplemented_launch)
        before_unimpl_inbox = fresh_db.pending_count(worker.id)
        unimpl_job, _ = jobs.reserve_job(
            fresh_db,
            worker.id,
            ["pytest", "-q"],
            request_key="unimplemented-launch-call",
            now=now,
        )
        unimpl_settled = jobs.acknowledge_job_receipt(
            fresh_db,
            unimpl_job.id,
            owner_agent_id=worker.id,
            now=now + 1.0,
        )
        assert unimpl_settled.lifecycle == jobs.JobLifecycle.FAILED.value
        assert unimpl_settled.finished_at is not None
        assert fresh_db.pending_count(worker.id) == before_unimpl_inbox + 1
        monkeypatch.setattr(jobs_executor, "launch_confined_job", fake_launch)

        # 7. Bounded reservation lifetime and refused launch owner notification.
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
