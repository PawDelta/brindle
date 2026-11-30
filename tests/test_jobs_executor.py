from __future__ import annotations

import json
from pathlib import Path
import socket
import sys
import time
from types import SimpleNamespace

import pytest

from brindle import guardrails, jobs, jobs_executor, permission_grants, permissions, spawn
from brindle.db import Agent, Workspace


def test_authorize_and_confine_job_launch(db, tmp_path, monkeypatch):
    now = time.time()
    ws = Workspace("ws-exec", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)

    agents_dir = tmp_path / ".brindle" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "confined-dev.md").write_text(
        "---\n"
        "name: confined-dev\n"
        "extends: developer\n"
        "write_scope: [subdir/allowed/**]\n"
        "read_scope: [subdir/**]\n"
        "env_allow: [SAFE_JOB_VAR]\n"
        "---\n"
        "Confined worker profile.\n",
        encoding="utf-8",
    )
    (agents_dir / "unenforceable-dev.md").write_text(
        "---\n"
        "name: unenforceable-dev\n"
        "extends: developer\n"
        'write_scope: [subdir/**/*.py, "!subdir/generated/**"]\n'
        "---\n"
        "Profile with negated glob scope.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(guardrails, "entitled", lambda: True)

    worker = Agent("w-exec", ws.id, "confined-dev", "claude", None, "assign", "processing", "%1", None, now)
    bad_worker = Agent("w-bad-scope", ws.id, "unenforceable-dev", "claude", None, "assign", "processing", "%2", None, now)
    db.add_agent(worker)
    db.add_agent(bad_worker)

    sub = tmp_path / "subdir"
    sub.mkdir()
    allowed_dir = sub / "allowed"
    allowed_dir.mkdir()
    outside_write = tmp_path / "outside_scope.txt"
    outside_read = tmp_path / "outside_secret.txt"
    outside_read.write_text("classified", encoding="utf-8")

    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(sys.executable)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener_port = listener.getsockname()[1]

    # Verify the controlled local listener is reachable unconfined before testing confinement.
    with socket.create_connection(("127.0.0.1", listener_port)) as unconfined_conn:
        accepted, _ = listener.accept()
        accepted.close()
        assert unconfined_conn.getpeername()[1] == listener_port

    probe_script = sub / "probe_confinement.py"
    probe_script.write_text(
        "import errno, json, os, socket, sys\n"
        "from pathlib import Path\n"
        "outside_w = Path(sys.argv[1])\n"
        "outside_r = Path(sys.argv[2])\n"
        "out_file = Path(sys.argv[3])\n"
        "target_port = int(sys.argv[4])\n"
        "def attempt():\n"
        "    w_denied = r_denied = n_denied = False\n"
        "    try:\n"
        "        outside_w.write_text('escape', encoding='utf-8')\n"
        "    except OSError:\n"
        "        w_denied = True\n"
        "    try:\n"
        "        outside_r.read_text(encoding='utf-8')\n"
        "    except OSError:\n"
        "        r_denied = True\n"
        "    s = None\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "        s.connect(('127.0.0.1', target_port))\n"
        "    except PermissionError:\n"
        "        n_denied = True\n"
        "    except OSError as exc:\n"
        "        n_denied = exc.errno in (errno.EPERM, errno.EACCES, errno.ENETUNREACH, errno.EHOSTUNREACH)\n"
        "    finally:\n"
        "        if s is not None:\n"
        "            s.close()\n"
        "    return {'write_denied': w_denied, 'read_denied': r_denied, 'net_denied': n_denied}\n"
        "if '--descendant' in sys.argv:\n"
        "    out_file.write_text(json.dumps(attempt()), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "child = attempt()\n"
        "rc = os.spawnv(os.P_WAIT, sys.executable, [sys.executable, __file__, str(outside_w), str(outside_r), str(out_file), str(target_port), '--descendant'])\n"
        "desc = json.loads(out_file.read_text(encoding='utf-8')) if rc == 0 and out_file.exists() else {}\n"
        "print(json.dumps({\n"
        "    'cwd': os.getcwd(),\n"
        "    'exe': sys.executable,\n"
        "    'has_secret': 'ANTHROPIC_API_KEY' in os.environ,\n"
        "    'child': child,\n"
        "    'descendant': desc,\n"
        "}))\n",
        encoding="utf-8",
    )

    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-exec-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-exec-1",
            command_key="job:v1:exec1",
            command_display="python probe_confinement.py",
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
    monkeypatch.setenv("SAFE_JOB_VAR", "permitted-value")
    monkeypatch.setenv("UNLISTED_RANDOM_VAR", "must-not-pass")
    probe_argv = [
        "python",
        str(probe_script),
        str(outside_write),
        str(outside_read),
        str(allowed_dir / "descendant.json"),
        str(listener_port),
    ]
    env = jobs_executor.build_job_environment(db, worker, ws, probe_argv, cwd="subdir")
    assert env.cwd == str(sub.resolve())
    assert Path(env.executable) == venv_python
    assert "ANTHROPIC_API_KEY" not in env.env
    assert env.env.get("SAFE_JOB_VAR") == "permitted-value"
    assert "UNLISTED_RANDOM_VAR" not in env.env

    # 3. Organization deny for an otherwise-safe command and one-use approval enforcement.
    safe_org_blocked_cmd = "pytest tests/test_org_blocked.py -q"
    org_control = SimpleNamespace(
        group=None,
        rule=f"bash exact {safe_org_blocked_cmd}",
        decision="deny",
        reason="blocked by organization policy",
    )
    monkeypatch.setattr(
        permission_grants,
        "org_limits",
        lambda _repo_root: permission_grants.OrgLimits(
            False,
            deny=(permission_grants.org_rule(f"bash exact {safe_org_blocked_cmd}"),),
            controls=(org_control,),
            org_name="Acme",
        ),
    )
    denied = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        ["pytest", "tests/test_org_blocked.py", "-q"],
        cwd="subdir",
    )
    assert not denied.allowed

    wrapper_denied = jobs_executor.authorize_job_launch(db, worker, ws, ["bash", "-c", "echo hi"], cwd="subdir")
    assert not wrapper_denied.allowed
    flag_denied = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        ["pytest", "--dangerously-skip-permissions"],
        cwd="subdir",
    )
    assert not flag_denied.allowed
    missing_dep = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        ["nonexistent_tool_for_job_test", "--version"],
        cwd="subdir",
    )
    assert not missing_dep.allowed and missing_dep.missing_dependencies == ("nonexistent_tool_for_job_test",)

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

    # 4. An unenforceable write_scope on a real profile refuses admission and never spawns a process.
    spawned: list[object] = []
    real_start = spawn.start
    monkeypatch.setattr(spawn, "start", lambda *a, **k: spawned.append(a) or real_start(*a, **k))
    bad_sandbox = jobs_executor.derive_sandbox_policy(db, bad_worker, ws, env)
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

    # 5. Allowed confined launch executes in the owner's cwd and interpreter, enforces read,
    # write, and network boundaries on the child and its descendant, and completes cleanly.
    try:
        launched = jobs_executor.launch_confined_job(
            db,
            job,
            approved_once,
            spool_dir=str(tmp_path / "spool"),
        )
        wrapper_status = jobs_executor.wait_for_wrapper(launched)
        assert wrapper_status is not None and wrapper_status.finished_at is not None
    finally:
        listener.close()

    with pytest.raises(PermissionError):
        jobs_executor.launch_confined_job(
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
    assert probed["child"] == {"write_denied": True, "read_denied": True, "net_denied": True}
    assert probed["descendant"] == {"write_denied": True, "read_denied": True, "net_denied": True}
    assert not outside_write.exists()
