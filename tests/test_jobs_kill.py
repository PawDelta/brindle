"""One-step job kill and restart recovery (docs/design/jobs.md Task 6).

Interleavings of job exit (E), kill claim commit (C), wrapper signal and
publish (D), sweep (S), daemon restart recovery (R) and launch (L), and what
covers each. "Construction" names the mechanism that makes it impossible.

 1. C, D, reconcile: killed ......... test_claim_is_visible_to_concurrent_dispatch,
                                      test_live_wrapper_signals_its_group_and_publishes_the_claim
 2. second kill while C's delivery is in flight here: no new claim, no send
                                      ...... test_claim_is_visible_to_concurrent_dispatch
 3. kill on a terminal job: recorded outcome, no send ... same test, last call
 4. C, wrapper signaled, S before publish: claim stays open, then killed
                                      ...... test_live_wrapper_signals_its_group_and_publishes_the_claim
 5. C, failed delivery, E: exit wins, claim cleared, no second send
                                      ...... test_interrupted_delivery_then_normal_exit
 6. C, failed delivery or R before delivery, kill again: same claim delivered
                                      ...... test_open_claim_is_delivered_again_after_restart[False]
 7. C, D, R before reconcile: R commits killed from the claim match
                                      ...... test_open_claim_is_delivered_again_after_restart[True]
 8. E published, kill before any reconcile: exit committed, nothing claimed
                                      ...... test_interrupted_delivery_then_normal_exit (second kill)
 9. E and D inside the wrapper: construction (both hold outcome_lock; whoever
    clears "running" first wins, the other sees it cleared)
10. D publishes, wrapper exits, S before the killer reconciles: construction
    (C commits before any delivery, so S always sees the matching claim)
11. wrapper dies between signal and publish, or with no outcome: lost
                                      ...... test_wrapper_dead_with_no_outcome[no_process]
12. wrapper PID reused by another user / by this user / host rebooted: lost
                                      ...... test_wrapper_dead_with_no_outcome[other_user|reused_pid|rebooted]
13. identity changes between resolution and C: refused, nothing claimed
                                      ...... test_identity_change_before_claim
14. authority revoked between resolution and C ... test_authority_revoked_at_claim
15. identity changes after C, before D: construction (delivery uses the record
    read under the write lock; the wrapper checks its key and signals only its
    own anchored group; the daemon checks the control peer's PID)
16. kill while starting or after a reboot: refused, nothing claimed
                                      ...... test_kill_needs_verified_live_control
17. wait without job identity (declared, or linked to a row that lost it):
    refused, nothing signaled ........ test_unidentified_wait_has_no_legacy_kill
18. L released, R before the wrapper publishes: R waits; publication then
    resumes it as running ............ test_recover_wrapper_published_before_launcher_persisted_group,
                                             test_wrapper_survives_daemon_closing_pipe_after_release
    The wrapper publishing right after recovery's read found no record is
    the same window: absent versus invalid comes from one read of the file,
    and a fresh record is revalidated before anything is settled
                                      ...... same test (publication injected after the first read)
18b. live wrapper whose record or log can't be verified (starting with a
    replaced log, running with its log or record gone): lost, the wait woken
                                      ...... test_recovery_settles_unverifiable_survivors
18c. C, wrapper accepts but the reply times out, log lost, S: the open claim
    keeps the row; the wrapper's record then settles it as killed
                                      ...... test_sweep_keeps_a_claim_the_wrapper_may_have_accepted
19. R settles a reservation an earlier daemon is still launching: the release
    gate refuses, nothing runs ...... test_launch_owns_its_outcome_against_recovery[startup]
20. L released, wrapper dies at startup, S runs: launch records refused, not lost
                                      ...... test_launch_owns_its_outcome_against_recovery[sweep]
21. R vs S, R vs kill: construction (recovery finishes before the server and
    the sweep start) ................. test_daemon_startup_reconciles_jobs
22. S vs kill vs S: construction (each decision is one BEGIN IMMEDIATE
    transaction that rereads the row)
"""

from __future__ import annotations

import asyncio
import json
import os
import select
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_daemon_api import _read_request

from brindle import agents, jobs, jobs_executor, mcp_server, pidctl, spawn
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
    log = tmp_path / "job.log"
    log.touch()
    job = db.add_job(jobs.Job(
        id="job", owner_agent_id="worker", workspace_id=ws.id, repo_root=str(tmp_path),
        request_key="request", command_key="command", command_display="pytest", cwd=".",
        created_at=1, lifecycle="running", wrapper_id="wrapper", wrapper_state_path=str(record),
        pid=os.getpid(), pgid=54321, process_created_at=1, boot_id=spawn.boot_id(),
        log_path=str(log), log_inode=log.stat().st_ino,
    ))

    def publish(**outcome):
        record.write_text(json.dumps({
            "wrapper_id": job.wrapper_id, "pid": job.pid, "pgid": job.pgid,
            "boot_id": job.boot_id, "process_created_at": job.process_created_at,
            "control_socket": "/unused", "control_key": "test-key", "running": True,
            "log_inode": job.log_inode, **outcome,
        }))

    publish()
    return job, publish


def _kill_as_worker(db, job, **kwargs):
    return jobs.kill_job(db, job.id, requested_by="owner", caller_agent_id=job.owner_agent_id, **kwargs)


def test_claim_is_visible_to_concurrent_dispatch(db, running_job, monkeypatch):
    job, publish = running_job
    sends = []

    def deliver(**request):
        sends.append(request)
        concurrent = DB(db.path)
        try:
            assert _kill_as_worker(concurrent, job).lifecycle == "running"
        finally:
            concurrent.conn.close()
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver, raising=False)
    assert _kill_as_worker(db, job).lifecycle == "killed"
    assert _kill_as_worker(db, job).lifecycle == "killed"
    assert len(sends) == 1


def test_interrupted_delivery_then_normal_exit(db, running_job, monkeypatch):
    job, publish = running_job
    sends = []

    def deliver(**request):
        sends.append(request)
        raise TimeoutError

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver, raising=False)
    assert _kill_as_worker(db, job).lifecycle == "running"
    publish(running=False, exit_code=0)
    settled = _kill_as_worker(db, job)
    assert settled.lifecycle == "succeeded" and settled.kill_claim_id is None
    assert len(sends) == 1


@pytest.mark.parametrize("published_before_restart", [False, pytest.param(True, marks=pytest.mark.variant(
    "a kill published while the daemon was down is attributed by its claim at restart, with no second send"))])
def test_open_claim_is_delivered_again_after_restart(db, running_job, monkeypatch, published_before_restart):
    job, publish = running_job
    claims = []

    def deliver(**request):
        claims.append(request["claim_id"])
        if len(claims) == 1:
            raise ConnectionRefusedError
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    assert _kill_as_worker(db, job).lifecycle == "running"
    claim = db.get_job(job.id).kill_claim_id
    if published_before_restart:
        publish(running=False, group_killed=True, claim_id=claim, term_signal=9)
    recovered, = jobs.recover_jobs_on_startup(db)
    assert recovered.lifecycle == ("killed" if published_before_restart else "running")
    assert _kill_as_worker(db, job).lifecycle == "killed"
    assert claims == [claim] * (1 if published_before_restart else 2)


@pytest.mark.parametrize("gap", [
    pytest.param("starting", marks=pytest.mark.variant(
        "a kill between the wrapper's publish and the launcher's RUNNING write signals nothing")),
    pytest.param("rebooted", marks=pytest.mark.variant(
        "a job row from before a reboot names PIDs the new boot may reuse")),
])
def test_kill_needs_verified_live_control(db, running_job, monkeypatch, gap):
    job, _ = running_job

    def deliver(**request):
        raise AssertionError("an unverified job was signaled")

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    if gap == "starting":
        job = db.update_job(job.id, lifecycle="starting")
    else:
        monkeypatch.setattr(spawn, "boot_id", lambda: "other-boot-id")
    with pytest.raises(RuntimeError):
        _kill_as_worker(db, job)
    assert db.get_job(job.id).kill_claim_id is None


@pytest.mark.parametrize("proof", ["no_process", "other_user", pytest.param("reused_pid", marks=pytest.mark.variant(
    "only the birth stamp proves this user's process reused the wrapper PID")), "rebooted"])
def test_wrapper_dead_with_no_outcome(db, running_job, monkeypatch, proof):
    from brindle.daemon import process_probe

    job, _ = running_job
    monkeypatch.setattr(spawn, "terminate_job_wrapper", lambda **request: None, raising=False)
    _kill_as_worker(db, job)

    def gone(pid):
        raise ProcessLookupError if proof == "no_process" else PermissionError

    if proof in ("no_process", "other_user"):
        monkeypatch.setattr(pidctl, "probe", gone)     # os.kill(pid, 0) off Windows, a handle lookup on it
    elif proof == "reused_pid":
        db.update_job(job.id, wrapper_birth="1:1")
        monkeypatch.setattr(process_probe, "birth", lambda pid: "2:2")
    else:
        db.update_job(job.id, boot_id="old-boot-uuid")
        monkeypatch.setattr(spawn, "boot_id", lambda: "new-boot-uuid")
    assert jobs.recover_jobs_on_startup(db)[0].lifecycle == "lost"


@pytest.mark.parametrize("settled_by", ["startup", pytest.param("sweep", marks=pytest.mark.variant(
    "regression: a sweep during this daemon's launch left a startup refusal recorded as lost"))])
def test_launch_owns_its_outcome_against_recovery(db, running_job, tmp_path, monkeypatch, settled_by):
    job, _ = running_job
    job = db.update_job(job.id, lifecycle="starting", pid=None, pgid=None, boot_id=None,
                        process_created_at=None, wrapper_id=None, wrapper_state_path=None)
    env = jobs_executor.JobEnvironment(
        cwd=os.path.realpath(tmp_path), relative_cwd=".", executable=sys.executable, argv=("pytest",),
        env={}, toolchain_group="python", policy_digest="env", redacted_display="pytest",
    )
    sandbox = jobs_executor.SandboxPolicy(
        provider="claude", platform=sys.platform, worktree_root=os.path.realpath(tmp_path),
    )
    admission = jobs_executor.AdmissionResult(
        allowed=True, policy_digest=jobs_executor._compute_admission_digest(env, sandbox),
        environment=env, sandbox=sandbox,
    )
    allow = SimpleNamespace(decision="allow", reason="")
    monkeypatch.setattr(jobs_executor, "build_job_environment", lambda *args, **kwargs: env)
    monkeypatch.setattr(jobs_executor, "derive_sandbox_policy", lambda *args, **kwargs: sandbox)
    monkeypatch.setattr(jobs_executor, "_evaluate_command_decisions",
                        lambda *args, **kwargs: (allow, allow, [], None, ""))
    monkeypatch.setattr(spawn, "sandbox_command", lambda argv, **kwargs: list(argv))
    released = []

    def gone(pid, sig):
        raise ProcessLookupError

    def start(argv, *, before_release, **kwargs):
        if settled_by == "startup":
            # A new daemon's recovery settles the reservation an old one is still launching.
            jobs.recover_jobs_on_startup(db)
        before_release({"pid": 4242, "boot_id": spawn.boot_id(), "process_created_at": 2.0,
                        "wrapper_birth": None})
        released.append(argv)
        # The released wrapper dies during startup while a sweep runs.
        monkeypatch.setattr(os, "kill", gone)
        lifecycle._jobs_sweep(3)
        raise RuntimeError("sandbox refused the job")

    monkeypatch.setattr(spawn, "start_job_wrapper", start)
    with pytest.raises(RuntimeError):
        jobs_executor.launch_confined_job(db, job, admission, spool_dir=str(tmp_path / "spool"))
    settled = db.get_job(job.id)
    if settled_by == "startup":
        assert released == [] and settled.lifecycle == "lost" and settled.pid is None
    else:
        assert settled.lifecycle == "refused" and settled.failure_reason == "sandbox refused the job"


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


def test_kill_route_uses_verified_agent_peer(db, running_job, monkeypatch):
    job, publish = running_job
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {10: {"other"}, 11: {"worker"}}[pid])
    app = build_app("person-token")

    def deliver(**request):
        publish(running=False, group_killed=True, claim_id=request["claim_id"], term_signal=9)

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    path = f"/v1/jobs/{job.id}/kill"

    async def request():
        assert (await _read_request(app, path, {}, method="POST"))[0] == 403
        token = {"Authorization": "Bearer person-token"}
        status, _ = await _read_request(app, path, token, peer_pid=10, method="POST",
                                        payload={"caller_agent_id": "worker"})
        assert status == 403
        assert db.get_job(job.id).kill_claim_id is None
        status, body = await _read_request(app, path, {}, peer_pid=11, method="POST")
        assert status == 200 and body["lifecycle"] == "killed"
        # The owner reads the outcome on the same Unix socket, with no bearer token.
        status, body = await _read_request(app, f"/v1/jobs/{job.id}", {}, peer_pid=11)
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


def test_grandparent_cannot_claim_kill_through_guard(db, running_job, monkeypatch):
    job, _ = running_job
    db.update_agent("boss", parent_id="other")
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"other"})
    status, _ = asyncio.run(_read_request(
        build_app("person-token"), f"/v1/jobs/{job.id}/kill", {}, peer_pid=10, method="POST",
    ))
    assert status == 403
    assert db.get_job(job.id).kill_claim_id is None


def test_person_rung_is_notice_only_and_token_cannot_kill(db, running_job, monkeypatch):
    job, _ = running_job
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    db.update_agent("boss", status="paused")
    alert = jobs.open_or_advance_incident(db, job, ("overdue",), now=2)
    escalation = jobs.open_or_advance_incident(db, job, ("overdue",), now=alert.due_at)
    assert escalation.rung_state == "unavailable"
    assert not inbox._job_items(db, job.repo_root)
    jobs.open_or_advance_incident(db, job, ("overdue",), now=escalation.due_at)
    item, = inbox._job_items(db, job.repo_root)
    assert item.action is None
    monkeypatch.setattr(peer, "caller_agents", lambda pid: set())
    app = build_app("person-token")
    path = f"/v1/jobs/{job.id}/kill"
    token = {"Authorization": "Bearer person-token"}
    for pid in (None, 10):
        status, _ = asyncio.run(_read_request(app, path, token, peer_pid=pid, method="POST"))
        assert status == 403
    assert db.get_job(job.id).kill_claim_id is None


@pytest.mark.parametrize("idle_exit", [False, True])
def test_daemon_startup_reconciles_jobs(db, running_job, monkeypatch, idle_exit):
    from brindle import debuglog, login_shell_env
    from brindle.daemon import events
    from brindle.pro import warm_token

    job, publish = running_job
    publish(running=False, exit_code=0)
    resumed = []
    resume_seen = threading.Event()

    def resume(recovery):
        resumed.append(db.get_job(job.id).lifecycle)
        resume_seen.set()

    async def serve_fake(*, sockets):
        assert db.get_job(job.id).lifecycle == "succeeded"
        if idle_exit:
            assert await asyncio.to_thread(resume_seen.wait, 2)

    async def no_async(*args, **kwargs):
        return None

    def noop(*args, **kwargs):
        return None

    for name in ("_app_parent", "_raise_file_limit", "_reset_window_sizes", "_upgrade_sweep",
                 "_keep_codex_hook", "_retheme_sessions", "expect_on_start", "cleanup",
                 "start_live_docs", "done_pausing", "tune_gc"):
        monkeypatch.setattr(lifecycle, name, noop)
    for name in ("_watch", "stop_live_docs"):
        monkeypatch.setattr(lifecycle, name, no_async)
    monkeypatch.setattr(lifecycle, "prepare", lambda *args, **kwargs: ([], {"port": None}))
    monkeypatch.setattr(lifecycle, "make_server", lambda activity: SimpleNamespace(serve=serve_fake, started=False))
    monkeypatch.setattr(lifecycle, "resume_after_start", resume)
    monkeypatch.setattr(lifecycle, "signal", SimpleNamespace(signal=noop, SIGTERM=0, SIG_IGN=0))
    monkeypatch.setattr(spawn, "enable", noop)
    monkeypatch.setattr(login_shell_env, "load_in_background", noop)
    monkeypatch.setattr(events, "start_poller", noop)
    monkeypatch.setattr(debuglog, "Uploader", lambda: SimpleNamespace(start=noop))
    monkeypatch.setattr(warm_token, "start", noop)
    monkeypatch.setattr(warm_token, "stop", noop)
    monkeypatch.setattr(lifecycle.upgrade, "on_stale_launch", None)

    lifecycle.serve(idle_exit=idle_exit)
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


def test_recover_wrapper_published_before_launcher_persisted_group(db, running_job, monkeypatch):
    job, publish = running_job
    db.update_job(job.id, lifecycle="starting", pgid=None, log_inode=None)
    os.unlink(job.wrapper_state_path)
    probe = jobs_executor.probe_wrapper_status

    def publish_after_first_read(current):
        status = probe(current)
        if not os.path.exists(job.wrapper_state_path):
            publish()
        return status

    # Released, and the live wrapper publishes right after recovery's first
    # read found no record: recovery waits instead of calling it invalid.
    monkeypatch.setattr(jobs_executor, "probe_wrapper_status", publish_after_first_read)
    waiting, = jobs.recover_jobs_on_startup(db)
    assert waiting.lifecycle == "starting"

    recovered, = jobs_executor.reconcile_completed_wrappers(db)
    assert recovered.lifecycle == "running" and recovered.pgid == job.pgid
    assert recovered.log_inode == job.log_inode


def test_identity_change_before_claim(db, running_job, monkeypatch):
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


@pytest.mark.parametrize("wait", ["declared", pytest.param("linked_without_identity", marks=pytest.mark.variant(
    "a job wait whose row lost its process identity must not fall back to the wrapper record or a PID"))])
def test_unidentified_wait_has_no_legacy_kill(db, running_job, monkeypatch, wait):
    job, _ = running_job
    if wait == "declared":
        assert db.set_declared_wait(job.owner_agent_id, note="build", now=1)
    else:
        jobs.wait_for_job(db, job.owner_agent_id, job.id, now=1)
        db.update_job(job.id, pid=None, pgid=None, process_created_at=None)

    def signaled(*args, **kwargs):
        raise AssertionError("a process was signaled without verified job identity")

    for module, name in ((os, "kill"), (os, "killpg"), (spawn, "terminate_job_wrapper"), (spawn, "_end_group")):
        monkeypatch.setattr(module, name, signaled, raising=False)     # os.killpg: not on Windows
    with pytest.raises(RuntimeError):
        jobs.kill_agent_wait(db, job.owner_agent_id, requested_by="owner", caller_agent_id=job.owner_agent_id)
    assert db.get_job(job.id).kill_claim_id is None


def test_sweep_keeps_a_claim_the_wrapper_may_have_accepted(db, running_job, monkeypatch):
    job, publish = running_job

    def deliver(**request):
        # The wrapper accepted and signalled, but its reply came too late.
        raise TimeoutError

    monkeypatch.setattr(spawn, "terminate_job_wrapper", deliver)
    assert _kill_as_worker(db, job).lifecycle == "running"
    claim = db.get_job(job.id).kill_claim_id
    os.unlink(job.log_path)
    lifecycle._jobs_sweep(3)
    swept = db.get_job(job.id)
    assert swept.lifecycle == "running" and swept.kill_claim_id == claim

    publish(running=False, group_killed=True, claim_id=claim, term_signal=9)
    lifecycle._jobs_sweep(4)
    assert db.get_job(job.id).lifecycle == "killed"


@pytest.mark.parametrize("gap", [
    pytest.param("starting_log_replaced", marks=pytest.mark.variant(
        "regression: a starting row with a live wrapper and a mismatched log stayed active forever")),
    pytest.param("running_log_missing", marks=pytest.mark.variant(
        "a running row's log can vanish after launch; starting rows are checked before RUNNING is written")),
    pytest.param("running_record_missing", marks=pytest.mark.variant(
        "an absent record only waits while starting; a running row without one is lost")),
    "record_not_utf8",
    pytest.param("record_is_fifo", marks=pytest.mark.variant(
        "regression: opening a writerless FIFO without O_NONBLOCK stalls recovery in its transaction")),
    pytest.param("record_is_directory", marks=pytest.mark.variant(
        "regression: a directory record leaked its descriptor when fdopen refused it")),
])
def test_recovery_settles_unverifiable_survivors(db, running_job, monkeypatch, gap):
    job, publish = running_job
    opened, closed = [], set()
    real_open, real_close = os.open, os.close

    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def tracked_close(fd):
        closed.add(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "close", tracked_close)
    jobs.wait_for_job(db, job.owner_agent_id, job.id, now=1)
    if gap == "starting_log_replaced":
        db.update_job(job.id, lifecycle="starting", pgid=None, log_inode=None)
        publish(log_inode=job.log_inode + 1)
    elif gap == "running_log_missing":
        os.unlink(job.log_path)
    elif gap == "record_not_utf8":
        with open(job.wrapper_state_path, "wb") as record:
            record.write(b'{"wrapper_id": "\xff"}')
    else:
        os.unlink(job.wrapper_state_path)
        if gap == "record_is_fifo":
            if not hasattr(os, "mkfifo"):
                pytest.skip("os.mkfifo: Windows has no FIFOs, so a record can't be one")
            # No writer: a blocking open of the record would never return.
            os.mkfifo(job.wrapper_state_path)
        elif gap == "record_is_directory":
            os.mkdir(job.wrapper_state_path)

    settled, = jobs_executor.reconcile_completed_wrappers(db, now=5)
    assert settled.lifecycle == "lost"
    assert set(opened) <= closed    # no record descriptor outlives the probe
    assert db.get_agent_wait(job.owner_agent_id) is None
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=?", (job.owner_agent_id,)).fetchone()[0] == 1


@pytest.mark.skipif(not hasattr(select, "KQ_NOTE_EXEC"), reason="wrapper uses macOS kqueue")
def test_live_wrapper_signals_its_group_and_publishes_the_claim(db, running_job, tmp_path, monkeypatch):  # posix-only: its skipif runs it only where select has macOS's kqueue
    job, _ = running_job
    record = str(tmp_path / "state.json")
    gate = tmp_path / "gate"
    ready = tmp_path / "ready"
    signaled = tmp_path / "signaled"
    publish = tmp_path / "publish"
    os.mkfifo(gate)
    os.mkfifo(ready)
    os.mkfifo(signaled)
    os.mkfifo(publish)
    gate_fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
    ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    signaled_fd = os.open(signaled, os.O_RDWR | os.O_NONBLOCK)
    publish_fd = os.open(publish, os.O_RDWR | os.O_NONBLOCK)
    monkeypatch.setattr(spawn, "_WRAPPER_AFTER_SIGNAL_HOOK", f"""
with open({str(signaled)!r}, "wb") as marker:
    marker.write(b"x")
with open({str(publish)!r}, "rb") as gate:
    gate.read(1)
""")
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
        db.update_job(
            job.id, wrapper_id="live-kill", wrapper_state_path=record,
            pid=info["pid"], pgid=info["pgid"], process_created_at=info["process_created_at"],
            boot_id=info["boot_id"], wrapper_birth=info["wrapper_birth"],
            log_path=str(tmp_path / "out"), log_inode=info["log_inode"],
        )

        def kill():
            own = DB(db.path)
            try:
                return _kill_as_worker(own, job)
            finally:
                own.conn.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(kill)
            try:
                assert select.select([signaled_fd], [], [], 2)[0]
                assert jobs_executor.read_wrapper_state(record).running
                lifecycle._jobs_sweep(2)
                claimed = db.get_job(job.id)
                assert claimed.lifecycle == "running" and claimed.kill_claim_id
            finally:
                os.write(publish_fd, b"x")
            assert result.result().lifecycle == "killed"
        assert spawn.wait_job_wrapper("live-kill", max_wait=2)
        state = jobs_executor.read_wrapper_state(record)
        assert state.group_killed and state.claim_id == claimed.kill_claim_id
    finally:
        os.write(gate_fd, b"xx")
        spawn.wait_job_wrapper("live-kill", max_wait=2)
        os.close(ready_fd)
        os.close(gate_fd)
        os.close(signaled_fd)
        os.close(publish_fd)


@pytest.mark.skipif(not hasattr(select, "KQ_NOTE_EXEC"), reason="wrapper uses macOS kqueue")
def test_wrapper_survives_daemon_closing_pipe_after_release(db, running_job, tmp_path, monkeypatch):  # posix-only: its skipif runs it only where select has macOS's kqueue
    job, _ = running_job
    record = str(tmp_path / "state.json")
    gate = tmp_path / "gate"
    released = tmp_path / "released"
    acknowledge = tmp_path / "acknowledge"
    for pipe in (gate, released, acknowledge):
        os.mkfifo(pipe)
    gate_fd, released_fd, ack_fd = (
        os.open(pipe, os.O_RDWR | os.O_NONBLOCK) for pipe in (gate, released, acknowledge)
    )
    monkeypatch.setattr(spawn, "_WRAPPER_POST_EOF_HOOK", f"""
with open({str(released)!r}, "wb") as marker:
    marker.write(b"x")
with open({str(acknowledge)!r}, "rb") as gate:
    gate.read(1)
""")
    start = spawn.start

    class CloseAckPipe:
        def __init__(self, pipe):
            self.pipe = pipe

        def readline(self):
            ready, _, _ = select.select([released_fd, self.pipe], [], [], 2)
            if released_fd not in ready and self.pipe in ready:
                return self.pipe.readline()
            assert released_fd in ready
            self.pipe.close()
            os.write(ack_fd, b"x")
            return ""

        def close(self):
            self.pipe.close()

    def start_with_abandoned_receiver(*args, **kwargs):
        proc = start(*args, **kwargs)
        proc.stdout = CloseAckPipe(proc.stdout)
        return proc

    monkeypatch.setattr(spawn, "start", start_with_abandoned_receiver)

    def stage(identity):
        db.update_job(job.id, lifecycle="starting", wrapper_id="abandoned-ack",
                      wrapper_state_path=record, pgid=None, **identity)

    try:
        with pytest.raises(spawn.JobWrapperLaunchUncertain):
            spawn.start_job_wrapper(
                [sys.executable, "-c", "import sys; open(sys.argv[1]).read(1)", str(gate)],
                wrapper_id="abandoned-ack", wrapper_state_path=record, log_path=str(tmp_path / "out"),
                cwd=str(tmp_path), env={}, before_release=stage,
            )
        os.write(gate_fd, b"x")
        assert spawn.wait_job_wrapper("abandoned-ack", max_wait=2)
        recovered, = jobs.recover_jobs_on_startup(db)
        assert recovered.lifecycle == "succeeded"
    finally:
        os.write(ack_fd, b"x")
        os.write(gate_fd, b"x")
        spawn.wait_job_wrapper("abandoned-ack", max_wait=2)
        for fd in (gate_fd, released_fd, ack_fd):
            os.close(fd)
