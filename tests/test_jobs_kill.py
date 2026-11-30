from __future__ import annotations

import json
import os
import signal
import time

import pytest

from brindle import jobs, jobs_executor
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 6")
def test_one_step_kill_verifies_group_identity_and_stops_job_tree(db, tmp_path, monkeypatch):
    now = time.time()
    ws = Workspace("ws-kill", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-kill", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    other_worker = Agent("w-other", ws.id, "developer", "claude", None, "assign", "processing", "%2", None, now)
    db.add_agent(worker)
    db.add_agent(other_worker)

    # Track every process or process-group signal issued during kill and recovery.
    signaled_groups: list[tuple[int, int]] = []
    signaled_pids: list[tuple[int, int]] = []
    alive_members: dict[int, set[int]] = {43210: {43210, 43211}, 54320: {54320, 54321}}

    def fake_killpg(pgid: int, sig: int) -> None:
        signaled_groups.append((pgid, sig))
        alive_members.get(pgid, set()).clear()

    def fake_kill(pid: int, sig: int) -> None:
        signaled_pids.append((pid, sig))

    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(os, "kill", fake_kill)

    # 1. Verified job group with a child process: one authorized kill action stops the group.
    wrapper_ok = tmp_path / "wrapper-ok.json"
    wrapper_ok.write_text(
        json.dumps({
            "wrapper_id": "wrap-ok",
            "pid": 43210,
            "pgid": 43210,
            "child_pids": [43211],
            "process_created_at": now,
            "boot_id": "boot-1",
            "running": True,
        }),
        encoding="utf-8",
    )
    job_ok = jobs.add_job(
        db,
        jobs.Job(
            id="job-kill-ok",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-kill-ok",
            command_key="job:v1:kill-ok",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
            wrapper_id="wrap-ok",
            wrapper_state_path=str(wrapper_ok),
            pid=43210,
            pgid=43210,
            process_created_at=now,
            boot_id="boot-1",
        ),
    )

    # 2. Group identity starts valid and changes on disk between resolution and action: nobody may be signaled.
    wrapper_mismatch = tmp_path / "wrapper-mismatch.json"
    wrapper_mismatch.write_text(
        json.dumps({
            "wrapper_id": "wrap-mismatch",
            "pid": 54320,
            "pgid": 54320,
            "process_created_at": now,
            "boot_id": "boot-1",
            "running": True,
        }),
        encoding="utf-8",
    )
    job_mismatch = jobs.add_job(
        db,
        jobs.Job(
            id="job-kill-mismatch",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-kill-mismatch",
            command_key="job:v1:kill-mismatch",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
            wrapper_id="wrap-mismatch",
            wrapper_state_path=str(wrapper_mismatch),
            pid=54320,
            pgid=54320,
            process_created_at=now,
            boot_id="boot-1",
        ),
    )

    real_db_get_job = db.get_job
    mutated_on_resolve = False

    def racing_get_job(job_id: str):
        nonlocal mutated_on_resolve
        resolved = real_db_get_job(job_id)
        if job_id == job_mismatch.id and resolved is not None and not mutated_on_resolve:
            mutated_on_resolve = True
            wrapper_mismatch.write_text(
                json.dumps({
                    "wrapper_id": "wrap-mismatch",
                    "pid": 54320,
                    "pgid": 99999,
                    "process_created_at": now + 10.0,
                    "boot_id": "boot-1",
                    "running": True,
                }),
                encoding="utf-8",
            )
        return resolved

    monkeypatch.setattr(db, "get_job", racing_get_job)

    # 3. Linked wait whose job lacks verified group identity must never fall through to legacy wait.pid inference.
    job_unverified = jobs.add_job(
        db,
        jobs.Job(
            id="job-kill-unverified",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-kill-unverified",
            command_key="job:v1:kill-unverified",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
            wrapper_id=None,
            pid=77777,
            pgid=None,
        ),
    )
    with db.tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO agent_waits "
            "(agent_id, kind, description, command, pid, since, last_progress_at, last_output_at, job_id) "
            "VALUES (?, 'job', 'linked wait', 'pytest -q', 77777, ?, ?, ?, ?)",
            (worker.id, now, now, now, job_unverified.id),
        )

    # Unauthorized caller (unrelated worker) is refused.
    assert not jobs.authorize_job_kill(db, job_ok, caller_kind="agent", caller_agent_id=other_worker.id)

    # Identity change between resolution and action, and linked-wait kill with missing group identity,
    # must refuse without signaling any PID or PGID.
    with pytest.raises((PermissionError, ValueError, RuntimeError)):
        jobs.kill_job(db, job_mismatch.id, requested_by="person", now=now + 2.0)
    assert mutated_on_resolve is True
    with pytest.raises((PermissionError, ValueError, RuntimeError)):
        jobs.kill_agent_wait(db, worker.id, requested_by="person", now=now + 3.0)
    with pytest.raises((PermissionError, ValueError, RuntimeError)):
        jobs.kill_job(db, job_unverified.id, requested_by="person", now=now + 3.0)
    assert signaled_groups == [] and signaled_pids == []
    assert alive_members[54320] == {54320, 54321}

    # Authorized kill on verified job_ok signals group 43210 once, stopping parent and child.
    assert jobs.authorize_job_kill(db, job_ok, caller_kind="person")
    killed = jobs.kill_job(db, job_ok.id, requested_by="person", now=now + 5.0)
    assert killed.lifecycle == jobs.JobLifecycle.KILLED.value
    assert alive_members[43210] == set()
    assert len(signaled_groups) == 1 and signaled_groups[0][0] == 43210
    assert signaled_groups[0][1] in (signal.SIGTERM, signal.SIGKILL)

    # Repeating kill on a terminal job returns its terminal state without signaling again.
    again = jobs.kill_job(db, job_ok.id, requested_by="person", now=now + 6.0)
    assert again.lifecycle == jobs.JobLifecycle.KILLED.value
    assert len(signaled_groups) == 1
