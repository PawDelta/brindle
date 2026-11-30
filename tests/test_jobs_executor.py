from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import pytest

from brindle import guardrails, jobs, jobs_executor, permissions, spawn
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 1")
def test_authorize_and_confine_job_launch(db, tmp_path, monkeypatch):
    now = time.time()
    ws = Workspace("ws-exec", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-exec", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_agent(worker)

    sub = tmp_path / "subdir"
    sub.mkdir()
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(sys.executable)

    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-exec-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-exec-1",
            command_key="job:v1:exec1",
            command_display="python -m pytest -q",
            cwd="subdir",
            created_at=now,
            lifecycle=jobs.JobLifecycle.STARTING.value,
            health_reasons='["stale"]',
        ),
    )
    assert jobs.JobLifecycle.STARTING.is_live and jobs.JobLifecycle.STARTING.is_active
    assert not jobs.JobLifecycle.STARTING.is_terminal
    assert job.is_live and job.is_active and not job.is_terminal
    assert job.reasons == ("stale",)

    # 1. Working-directory confinement resolves relative subdirectories and rejects escapes.
    resolved_cwd = jobs_executor.resolve_job_cwd(str(tmp_path), "subdir")
    assert resolved_cwd == str(sub.resolve())
    with pytest.raises(ValueError):
        jobs_executor.resolve_job_cwd(str(tmp_path), "../outside")

    # 2. Clean environment resolves the worktree's .venv/bin interpreter and omits secrets.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-must-not-leak")
    probe_argv = [
        "python",
        "-c",
        "import json, os, sys; print(json.dumps({'cwd': os.getcwd(), 'exe': sys.executable, 'has_secret': 'ANTHROPIC_API_KEY' in os.environ}))",
    ]
    env = jobs_executor.build_job_environment(db, worker, ws, probe_argv, cwd="subdir")
    assert env.cwd == str(sub.resolve())
    assert Path(env.executable) == venv_python
    assert "ANTHROPIC_API_KEY" not in env.env

    # 3. Organization deny and one-use approval enforcement through real admission.
    denied = jobs_executor.authorize_job_launch(db, worker, ws, ["rm", "-rf", "/"], cwd="subdir")
    assert not denied.allowed

    request = permissions.Request("claude", "bash", "Bash", command=" ".join(probe_argv))
    db.add_permission_request(worker.id, "one-use-1", json.dumps(request.to_dict()), "Ask first", channel="answered")
    db.update_permission_request(worker.id, "one-use-1", answer="allow")
    approved_once = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        probe_argv,
        cwd="subdir",
        approval_id="one-use-1",
    )
    assert approved_once.allowed
    reused_approval = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        probe_argv,
        cwd="subdir",
        approval_id="one-use-1",
    )
    assert not reused_approval.allowed

    # 4. An unenforceable write_scope refuses admission and never spawns a process.
    spawned: list[object] = []
    real_start = spawn.start
    monkeypatch.setattr(spawn, "start", lambda *a, **k: spawned.append(a) or real_start(*a, **k))
    monkeypatch.setattr(guardrails, "write_scope", lambda *a, **k: ["src/**/*.py", "!src/generated/**"])
    bad_sandbox = jobs_executor.derive_sandbox_policy(db, worker, ws, env)
    assert not bad_sandbox.enforceable
    with pytest.raises((PermissionError, ValueError, RuntimeError)):
        jobs_executor.launch_confined_job(
            db,
            job,
            jobs_executor.AdmissionResult(
                allowed=False,
                reason=bad_sandbox.refusal_reason or "unenforceable write_scope",
                environment=env,
                sandbox=bad_sandbox,
            ),
            spool_dir=str(tmp_path / "spool"),
        )
    assert spawned == []

    # 5. Allowed confined launch executes in the owner's cwd and interpreter and enforces
    # read, write, and network boundaries on the child and its descendant.
    monkeypatch.setattr(guardrails, "write_scope", lambda *a, **k: None)
    launched = jobs_executor.launch_confined_job(
        db,
        job,
        approved_once,
        spool_dir=str(tmp_path / "spool"),
    )
    output = Path(launched.log_path).read_text(encoding="utf-8")
    probed = json.loads(output.strip().splitlines()[-1])
    assert probed["cwd"] == str(sub.resolve())
    assert Path(probed["exe"]) == venv_python
    assert probed["has_secret"] is False
