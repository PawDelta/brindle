from __future__ import annotations

import asyncio
import json
import os
import select
import sys
from types import SimpleNamespace

import pytest
from test_daemon_api import _read_request

from brindle import agents, jobs, jobs_executor, mcp_server, spawn
from brindle.daemon import lifecycle, peer
from brindle.daemon.app import build_app
from brindle.db import Agent, DB, Workspace
from brindle.service import inbox


@pytest.fixture
def running_job(db, tmp_path):
    ws = Workspace("ws-kill", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", 1)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%0", None, 1))
    db.add_agent(Agent("worker", ws.id, "developer", "claude", "boss", "assign", "processing", "%1", None, 1))
    db.add_agent(Agent("other", ws.id, "developer", "claude", None, "assign", "processing", "%2", None, 1))
    record = tmp_path / "wrapper.json"
    job = db.add_job(jobs.Job(
        id="job", owner_agent_id="worker", workspace_id=ws.id, repo_root=str(tmp_path),
        request_key="request", command_key="command", command_display="pytest", cwd=".",
        created_at=1, lifecycle="running", wrapper_id="wrapper", wrapper_state_path=str(record),
        pid=os.getpid(), pgid=54321, process_created_at=1, boot_id=spawn.boot_id(),
    ))

    def publish(**outcome):
        record.write_text(json.dumps({
            "wrapper_id": job.wrapper_id, "pid": job.pid, "pgid": job.pgid,
            "boot_id": job.boot_id, "process_created_at": job.process_created_at,
            "control_socket": "/unused", "control_key": "test-key", "running": True, **outcome,
        }))

    publish()
    return job, publish


def _kill_as_worker(db, job, **kwargs):
    return jobs.kill_job(db, job.id, requested_by="owner", caller_agent_id=job.owner_agent_id, **kwargs)


def test_claim_is_visible_to_concurrent_dispatch_and_sweep(db, running_job, monkeypatch):
    job, publish = running_job
    sends = []

    def deliver(**request):
        sends.append(request)
        concurrent = DB(db.path)
        try:
            assert _kill_as_worker(concurrent, job).lifecycle == "running"
        finally:
            concurrent.conn.close()
        lifecycle._jobs_sweep(2)
        assert db.get_job(job.id).lifecycle == "running"
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver, raising=False)
    assert _kill_as_worker(db, job).lifecycle == "killed"
    assert len(sends) == 1
    assert _kill_as_worker(db, job).lifecycle == "killed"


def test_interrupted_delivery_then_normal_exit(db, running_job, monkeypatch):
    job, publish = running_job

    def deliver(**request):
        raise TimeoutError

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver, raising=False)
    assert _kill_as_worker(db, job).lifecycle == "running"
    publish(running=False, exit_code=0)
    assert jobs.recover_jobs_on_startup(db)[0].lifecycle == "succeeded"


def test_wrapper_dead_with_no_outcome(db, running_job, monkeypatch):
    job, _ = running_job
    monkeypatch.setattr(spawn, "terminate_job_wrapper", lambda **request: None, raising=False)
    _kill_as_worker(db, job)

    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", gone)
    assert jobs.recover_jobs_on_startup(db)[0].lifecycle == "lost"


def test_authority_revoked_at_claim(db, running_job, monkeypatch):
    job, _ = running_job
    get_job = db.get_job

    def revoke_after_lookup(job_id):
        row = get_job(job_id)
        if not db.conn.in_transaction:
            with db.tx() as conn:
                conn.execute("UPDATE agents SET status='paused' WHERE id=?", (job.owner_agent_id,))
        return row

    monkeypatch.setattr(db, "get_job", revoke_after_lookup)
    with pytest.raises(PermissionError):
        jobs.kill_job(db, job.id, requested_by="owner", caller_agent_id=job.owner_agent_id)
    assert get_job(job.id).kill_claim_id is None


def test_kill_route_uses_verified_peer_or_person_token(db, running_job, monkeypatch):
    job, publish = running_job
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {10: {"other"}, 11: {"worker"}}[pid])
    app = build_app("person-token")

    def deliver(**request):
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    path = f"/v1/jobs/{job.id}/kill"

    async def request():
        assert (await _read_request(app, path, {}, method="POST"))[0] == 401
        token = {"Authorization": "Bearer person-token"}
        assert (await _read_request(app, path, token, method="POST"))[0] == 403
        status, _ = await _read_request(app, path, token, peer_pid=10, method="POST",
                                        payload={"caller_agent_id": "worker"})
        assert status == 403
        assert db.get_job(job.id).kill_claim_id is None
        status, body = await _read_request(app, path, {}, peer_pid=11, method="POST")
        assert status == 200 and body["lifecycle"] == "killed"

    asyncio.run(request())


def _fake_mcp_connection(monkeypatch, agent_id):
    app = build_app("person-token")
    monkeypatch.setenv("BRINDLE_AGENT_ID", agent_id)
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {agent_id})

    def dispatch(method, path):
        return asyncio.run(_read_request(app, path, {}, peer_pid=10, method=method))

    monkeypatch.setattr(mcp_server, "_daemon_job_call", dispatch)


def test_supervisor_can_kill_from_mcp_without_a_policy_grant(db, running_job, monkeypatch):
    job, publish = running_job
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    alert = jobs.open_or_advance_incident(db, job, ("overdue",), now=2)
    escalation = jobs.open_or_advance_incident(db, job, ("overdue",), now=alert.due_at)
    assert escalation.recipient_id == "boss"
    messages = db.conn.execute("SELECT body FROM inbox WHERE agent_id='boss'").fetchall()
    assert any("kill_job" in message["body"] and job.id in message["body"] for message in messages)

    _fake_mcp_connection(monkeypatch, "boss")

    def deliver(**request):
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    result = asyncio.run(mcp_server.mcp.call_tool("kill_job", {"job_id": job.id}))
    assert json.loads(result.content[0].text)["lifecycle"] == "killed"
    assert db.get_job(job.id).kill_requested_by == "boss"


def test_unrelated_agent_cannot_kill_from_mcp(db, running_job, monkeypatch):
    job, _ = running_job
    _fake_mcp_connection(monkeypatch, "other")

    with pytest.raises(mcp_server.ToolError):
        asyncio.run(mcp_server.mcp.call_tool("kill_job", {"job_id": job.id}))
    assert db.get_job(job.id).kill_claim_id is None


def test_person_inbox_kill_works_when_supervisor_is_unavailable(db, running_job, monkeypatch):
    job, publish = running_job
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    db.update_agent("boss", status="paused")
    alert = jobs.open_or_advance_incident(db, job, ("overdue",), now=2)
    escalation = jobs.open_or_advance_incident(db, job, ("overdue",), now=alert.due_at)
    assert escalation.rung_state == "unavailable"
    assert not inbox._job_items(db, job.repo_root)
    jobs.open_or_advance_incident(db, job, ("overdue",), now=escalation.due_at)
    item, = inbox._job_items(db, job.repo_root)

    def deliver(**request):
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    app = build_app("person-token")
    status, body = asyncio.run(_read_request(
        app, item.action.path, {"Authorization": "Bearer person-token"}, method=item.action.method,
    ))
    assert status == 200 and body["lifecycle"] == "killed"
    assert not inbox._job_items(db, job.repo_root)


@pytest.mark.parametrize("idle_exit", [False, True])
def test_daemon_startup_reconciles_jobs(db, running_job, monkeypatch, idle_exit):
    job, publish = running_job
    publish(running=False, exit_code=0)
    resumed = []
    monkeypatch.setattr(lifecycle, "resume_after_start", lambda recovery: resumed.append(db.get_job(job.id).lifecycle))
    app = SimpleNamespace(state=SimpleNamespace(resuming=idle_exit))

    async def start():
        task = await lifecycle._recover_after_start(lifecycle.Activity(app), lifecycle.Recovery(), idle_exit=idle_exit)
        if task is not None:
            await task

    asyncio.run(start())
    assert db.get_job(job.id).lifecycle == "succeeded"
    assert resumed == (["succeeded"] if idle_exit else [])


def test_completion_closes_incident_without_clearing_replacement_wait(db, running_job, monkeypatch):
    job, publish = running_job
    jobs.wait_for_job(db, job.owner_agent_id, job.id, now=1)
    jobs.open_or_advance_incident(db, job, ("stale",), now=2)

    def deliver(**request):
        with db.tx() as conn:
            conn.execute("DELETE FROM agent_waits WHERE agent_id=?", (job.owner_agent_id,))
        assert db.set_declared_wait(job.owner_agent_id, note="replacement", now=3)
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    assert _kill_as_worker(db, job, now=4).lifecycle == "killed"
    assert db.get_agent_wait(job.owner_agent_id).kind == "declared"
    assert db.get_job_incident(job.id).resolved_at == 4


def test_recover_wrapper_published_before_launcher_persisted_group(db, running_job, tmp_path):
    job, publish = running_job
    log = tmp_path / "job.log"
    log.touch()
    db.update_job(job.id, lifecycle="starting", pgid=None, log_path=str(log))
    publish(log_inode=log.stat().st_ino)

    recovered, = jobs.recover_jobs_on_startup(db)
    assert recovered.lifecycle == "running" and recovered.pgid == job.pgid


def test_identity_change_before_claim_and_unidentified_linked_wait(db, running_job, monkeypatch):
    job, publish = running_job
    get_job = db.get_job

    def replace_on_lookup(job_id):
        row = get_job(job_id)
        if not db.conn.in_transaction:
            publish(pgid=123)
        return row

    monkeypatch.setattr(db, "get_job", replace_on_lookup)
    jobs.wait_for_job(db, job.owner_agent_id, job.id, now=1)
    with pytest.raises(RuntimeError):
        jobs.kill_agent_wait(db, job.owner_agent_id, requested_by="owner", caller_agent_id=job.owner_agent_id)
    assert get_job(job.id).kill_claim_id is None


@pytest.mark.skipif(not hasattr(select, "KQ_NOTE_EXEC"), reason="wrapper uses macOS kqueue")
def test_live_wrapper_signals_its_group_and_publishes_the_claim(tmp_path):
    record = str(tmp_path / "state.json")
    gate = tmp_path / "gate"
    ready = tmp_path / "ready"
    os.mkfifo(gate)
    os.mkfifo(ready)
    gate_fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
    ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    target = """
import os, sys
gate = os.open(sys.argv[1], os.O_RDONLY)
if os.fork():
    with open(sys.argv[2], "w") as ready:
        ready.write("ready")
os.read(gate, 1)
"""
    try:
        info = spawn.start_job_wrapper(
            [sys.executable, "-c", target, str(gate), str(ready)],
            wrapper_id="live-kill", wrapper_state_path=record, log_path=str(tmp_path / "out"),
            cwd=str(tmp_path), env={},
        )
        assert select.select([ready_fd], [], [], 2)[0]
        state = jobs_executor.read_wrapper_state(record)
        spawn.terminate_job_wrapper(
            control_socket=state.control_socket, control_key=state.control_key, claim_id="test-claim",
            pid=info["pid"],
        )
        assert spawn.wait_job_wrapper("live-kill", max_wait=2)
        state = jobs_executor.read_wrapper_state(record)
        assert state.group_killed and state.claim_id == "test-claim"
    finally:
        os.write(gate_fd, b"xx")
        spawn.wait_job_wrapper("live-kill", max_wait=2)
        os.close(ready_fd)
        os.close(gate_fd)
