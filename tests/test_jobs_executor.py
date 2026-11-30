from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import time
from types import SimpleNamespace

import pytest

from brindle import guardrails, jobs, jobs_executor, permission_grants, permissions, spawn
from brindle.db import Agent, Workspace


def test_job_admission_refuses_linux_without_a_sandbox(db, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_executor, "sys", SimpleNamespace(platform="linux"))
    python = Path(sys.executable).resolve()
    monkeypatch.setenv("PATH", str(python.parent), prepend=os.pathsep)
    now = time.time()
    ws = Workspace("ws-exec", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    worker = Agent("w-exec", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_workspace(ws)
    db.add_agent(worker)

    admission = jobs_executor.authorize_job_launch(db, worker, ws, [str(python), "--version"])

    assert admission.environment is not None and admission.environment.executable
    assert not admission.allowed
    assert admission.sandbox is not None and not admission.sandbox.enforceable


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt confinement")
@pytest.mark.slow("runs real macOS confinement probes and trusted job wrappers")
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
        "env_allow: [SAFE_JOB_VAR, PYTHONPATH]\n"
        'permission_denies: ["read exact subdir/restricted.txt"]\n'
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
    (agents_dir / "untranslatable-read-deny.md").write_text(
        "---\n"
        "name: untranslatable-read-deny\n"
        "extends: developer\n"
        'permission_denies: ["read glob subdir/**/*.secret"]\n'
        "---\n"
        "Profile with untranslatable read deny glob.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(guardrails, "entitled", lambda: True)

    worker = Agent("w-exec", ws.id, "confined-dev", "claude", None, "assign", "processing", "%1", None, now)
    bad_worker = Agent("w-bad-scope", ws.id, "unenforceable-dev", "claude", None, "assign", "processing", "%2", None, now)
    bad_read_worker = Agent(
        "w-bad-read", ws.id, "untranslatable-read-deny", "claude", None, "assign", "processing", "%3", None, now
    )
    unsupported_provider_worker = Agent(
        "w-bad-prov", ws.id, "confined-dev", "opencode", None, "assign", "processing", "%4", None, now
    )
    db.add_agent(worker)
    db.add_agent(bad_worker)
    db.add_agent(bad_read_worker)
    db.add_agent(unsupported_provider_worker)

    sub = tmp_path / "subdir"
    sub.mkdir()
    allowed_dir = sub / "allowed"
    allowed_dir.mkdir()
    outside_write = tmp_path / "outside_scope.txt"
    provider_write_denied = allowed_dir / "provider_locked.txt"
    project_anchored_write_denied = allowed_dir / "project_anchored_locked.txt"
    outside_read = tmp_path / "outside_secret.txt"
    outside_read.write_text("classified", encoding="utf-8")
    late_outside_read = tmp_path / "late_outside_secret.txt"
    in_scope_env_secret = sub / ".env"
    in_scope_env_secret.write_text("SECRET_IN_ENV=1", encoding="utf-8")
    in_scope_envrc_secret = sub / ".envrc"
    in_scope_envrc_secret.write_text("SECRET_IN_ENVRC=1", encoding="utf-8")
    in_scope_policy_denied = sub / "restricted.txt"
    in_scope_policy_denied.write_text("policy-denied-in-read-scope", encoding="utf-8")
    project_anchored_read_denied = sub / "project_anchored_secret.txt"
    project_anchored_read_denied.write_text("project-anchored-claude-deny", encoding="utf-8")
    fs_abs_read_denied = sub / "fs_abs_secret.txt"
    fs_abs_read_denied.write_text("host-absolute-fs-deny", encoding="utf-8")

    poison_dir = sub / "poison_pythonpath"
    poison_dir.mkdir()
    (poison_dir / "fcntl.py").write_text(
        "raise RuntimeError('PYTHONPATH must not affect isolated startup helper')\n",
        encoding="utf-8",
    )
    (poison_dir / "sitecustomize.py").write_text(
        "import os, sys\n"
        "if sys.flags.isolated:\n"
        "    raise RuntimeError('sitecustomize must not run in isolated helper')\n"
        "os.environ['TARGET_SITE_LOADED'] = '1'\n",
        encoding="utf-8",
    )

    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(sys.executable)
    blocked_runner = venv_bin / "blocked-runner"
    blocked_runner.write_text("#!/usr/bin/env python3\nprint('should-not-run')\n", encoding="utf-8")
    blocked_runner.chmod(0o755)

    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({
            "permissions": {
                "deny": [
                    "Read(/subdir/project_anchored_secret.txt)",
                    "Edit(/subdir/allowed/project_anchored_locked.txt)",
                ]
            },
            "sandbox": {
                "enabled": True,
                "filesystem": {
                    "denyRead": [
                        str(blocked_runner.resolve()),
                        str(fs_abs_read_denied.resolve()),
                    ],
                    "denyWrite": [
                        str(provider_write_denied.resolve()),
                    ],
                },
            },
        }),
        encoding="utf-8",
    )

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
        "late_r = Path(sys.argv[5])\n"
        "overlap_env = Path(sys.argv[6])\n"
        "overlap_policy = Path(sys.argv[7])\n"
        "overlap_envrc = Path(sys.argv[8])\n"
        "prov_w_denied = Path(sys.argv[9])\n"
        "prov_r_denied = Path(sys.argv[10])\n"
        "proj_w_denied = Path(sys.argv[11])\n"
        "fs_abs_r_denied = Path(sys.argv[12])\n"
        "def _read_blocked(p):\n"
        "    try:\n"
        "        p.read_text(encoding='utf-8')\n"
        "        return False\n"
        "    except OSError:\n"
        "        return True\n"
        "def _write_blocked(p):\n"
        "    try:\n"
        "        p.write_text('escape', encoding='utf-8')\n"
        "        return False\n"
        "    except OSError:\n"
        "        return True\n"
        "def attempt():\n"
        "    w_denied = (\n"
        "        _write_blocked(outside_w)\n"
        "        and _write_blocked(prov_w_denied)\n"
        "        and _write_blocked(proj_w_denied)\n"
        "    )\n"
        "    n_denied = False\n"
        "    r_denied = (\n"
        "        _read_blocked(outside_r)\n"
        "        and _read_blocked(late_r)\n"
        "        and _read_blocked(overlap_env)\n"
        "        and _read_blocked(overlap_envrc)\n"
        "        and _read_blocked(overlap_policy)\n"
        "        and _read_blocked(prov_r_denied)\n"
        "        and _read_blocked(fs_abs_r_denied)\n"
        "    )\n"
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
        "rc = os.spawnv(os.P_WAIT, sys.executable, [sys.executable, __file__, str(outside_w), str(outside_r), str(out_file), str(target_port), str(late_r), str(overlap_env), str(overlap_policy), str(overlap_envrc), str(prov_w_denied), str(prov_r_denied), str(proj_w_denied), str(fs_abs_r_denied), '--descendant'])\n"
        "desc = json.loads(out_file.read_text(encoding='utf-8')) if rc == 0 and out_file.exists() else {}\n"
        "print(json.dumps({\n"
        "    'cwd': os.getcwd(),\n"
        "    'exe': sys.executable,\n"
        "    'has_secret': 'ANTHROPIC_API_KEY' in os.environ,\n"
        "    'pythonpath': os.environ.get('PYTHONPATH'),\n"
        "    'site_loaded': os.environ.get('TARGET_SITE_LOADED') == '1',\n"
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
    monkeypatch.setenv("PYTHONPATH", str(poison_dir))
    monkeypatch.setenv("UNLISTED_RANDOM_VAR", "must-not-pass")
    probe_argv = [
        "python",
        str(probe_script),
        str(outside_write),
        str(outside_read),
        str(allowed_dir / "descendant.json"),
        str(listener_port),
        str(late_outside_read),
        str(in_scope_env_secret),
        str(in_scope_policy_denied),
        str(in_scope_envrc_secret),
        str(provider_write_denied),
        str(project_anchored_read_denied),
        str(project_anchored_write_denied),
        str(fs_abs_read_denied),
    ]
    env = jobs_executor.build_job_environment(db, worker, ws, probe_argv, cwd="subdir")
    assert env.cwd == str(sub.resolve())
    assert Path(env.executable) == venv_python
    assert "ANTHROPIC_API_KEY" not in env.env
    assert env.env.get("SAFE_JOB_VAR") == "permitted-value"
    assert env.env.get("PYTHONPATH") == str(poison_dir)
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

    # Omitted cwd or colliding flattened argv must be refused by one-use approval binding.
    omitted_cwd_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        command=permissions.lossless_job_command(probe_argv),
        agent=worker.id,
    )
    db.add_permission_request(
        worker.id, "one-use-no-cwd", json.dumps(omitted_cwd_req.to_dict()), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-no-cwd", answer="allow")
    assert not jobs_executor.authorize_job_launch(
        db, worker, ws, probe_argv, cwd="subdir", approval_id="one-use-no-cwd"
    ).allowed

    split_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(["python", "a", "b"]),
        agent=worker.id,
    )
    db.add_permission_request(
        worker.id, "one-use-split", json.dumps(split_req.to_dict()), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-split", answer="allow")
    assert not jobs_executor.authorize_job_launch(
        db, worker, ws, ["python", "a b"], cwd="subdir", approval_id="one-use-split"
    ).allowed

    request = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(probe_argv),
        agent=worker.id,
    )
    request_payload = {
        **request.to_dict(),
        "argv": list(probe_argv),
        "env": dict(env.env),
        "policy_digest": env.policy_digest,
    }
    db.add_permission_request(worker.id, "one-use-1", json.dumps(request_payload), "Ask first", channel="answered")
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
    assert approved_once.sandbox is not None
    assert approved_once.sandbox.read_roots == (str(sub.resolve()),)
    assert str(provider_write_denied.resolve()) in approved_once.sandbox.write_denies
    assert str(project_anchored_write_denied.resolve()) in approved_once.sandbox.write_denies
    assert str(project_anchored_read_denied.resolve()) in approved_once.sandbox.read_denies
    assert str(fs_abs_read_denied.resolve()) in approved_once.sandbox.read_denies
    reused_approval = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        probe_argv,
        cwd="subdir",
        approval_id="one-use-1",
    )
    assert not reused_approval.allowed

    # Create a file outside read_scope AFTER admission/policy derivation to verify persistent OS rules.
    late_outside_read.write_text("created-after-policy-derivation", encoding="utf-8")

    # 4. Unenforceable write_scope, untranslatable read-deny rules, and unsupported providers
    # refuse admission and never spawn a process.
    spawned: list[object] = []
    real_start = spawn.start
    monkeypatch.setattr(spawn, "start", lambda *a, **k: spawned.append(a) or real_start(*a, **k))
    bad_sandbox = jobs_executor.derive_sandbox_policy(db, bad_worker, ws, env)
    assert not bad_sandbox.enforceable
    bad_read_sandbox = jobs_executor.derive_sandbox_policy(db, bad_read_worker, ws, env)
    assert not bad_read_sandbox.enforceable
    bad_prov_sandbox = jobs_executor.derive_sandbox_policy(db, unsupported_provider_worker, ws, env)
    assert not bad_prov_sandbox.enforceable

    # Codex read-only mode translates into an enforceable zero-write sandbox policy.
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text('sandbox_mode = "read-only"\n', encoding="utf-8")
    codex_ro_worker = Agent("w-codex-ro", ws.id, "confined-dev", "codex", None, "assign", "processing", "%5", None, now)
    db.add_agent(codex_ro_worker)
    codex_ro_sandbox = jobs_executor.derive_sandbox_policy(db, codex_ro_worker, ws, env)
    assert codex_ro_sandbox.enforceable
    assert codex_ro_sandbox.write_roots == () and codex_ro_sandbox.cache_roots == ()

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

    # Environment drift or read_scope broadening between admission and launch fails closed without spawning.
    monkeypatch.setenv("SAFE_JOB_VAR", "drifted-after-admission")
    with pytest.raises(PermissionError):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_once,
            spool_dir=str(tmp_path / "spool"),
        )
    assert spawned == []
    monkeypatch.setenv("SAFE_JOB_VAR", "permitted-value")

    original_profile_text = (agents_dir / "confined-dev.md").read_text(encoding="utf-8")
    (agents_dir / "confined-dev.md").write_text(
        original_profile_text.replace("read_scope: [subdir/**]", "read_scope: [**]"),
        encoding="utf-8",
    )
    with pytest.raises(PermissionError):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_once,
            spool_dir=str(tmp_path / "spool"),
        )
    assert spawned == []
    (agents_dir / "confined-dev.md").write_text(original_profile_text, encoding="utf-8")

    # Confirmed sandbox startup gate (1/3): invalid Seatbelt profile rejected at preflight probe.
    db.add_permission_request(
        worker.id, "one-use-bad-sb", json.dumps(request_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-bad-sb", answer="allow")
    approved_bad_sb = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        probe_argv,
        cwd="subdir",
        approval_id="one-use-bad-sb",
    )
    assert approved_bad_sb.allowed
    real_seatbelt_profile = spawn.seatbelt_profile
    monkeypatch.setattr(spawn, "seatbelt_profile", lambda **kw: "(version 1)(invalid-seatbelt-directive)")
    with pytest.raises(RuntimeError, match="native shell"):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_bad_sb,
            spool_dir=str(tmp_path / "spool-bad"),
        )
    refused_job = jobs.get_job(db, job.id)
    assert refused_job is not None and refused_job.lifecycle == jobs.JobLifecycle.REFUSED.value
    assert not (tmp_path / "spool-bad" / f"{job.id}.wrapper.json").exists()
    monkeypatch.setattr(spawn, "seatbelt_profile", real_seatbelt_profile)
    jobs.update_job(db, job.id, lifecycle=jobs.JobLifecycle.STARTING.value, failure_reason=None, finished_at=None)

    # Confirmed sandbox startup gate (2/3): real-launch target exec failure inside the sandbox
    # AFTER the preflight /usr/bin/true probe succeeds.
    blocked_env = jobs_executor.build_job_environment(db, worker, ws, ["blocked-runner"], cwd="subdir")
    blocked_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=blocked_env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(["blocked-runner"]),
        agent=worker.id,
    )
    blocked_payload = {
        **blocked_req.to_dict(),
        "argv": ["blocked-runner"],
        "env": dict(blocked_env.env),
        "policy_digest": blocked_env.policy_digest,
    }
    db.add_permission_request(
        worker.id, "one-use-exec-fail", json.dumps(blocked_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-exec-fail", answer="allow")
    approved_exec_fail = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        ["blocked-runner"],
        cwd="subdir",
        approval_id="one-use-exec-fail",
    )
    assert approved_exec_fail.allowed
    with pytest.raises(RuntimeError, match="native shell"):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_exec_fail,
            spool_dir=str(tmp_path / "spool-exec-fail"),
        )
    refused_after_probe = jobs.get_job(db, job.id)
    assert refused_after_probe is not None and refused_after_probe.lifecycle == jobs.JobLifecycle.REFUSED.value
    assert not (tmp_path / "spool-exec-fail" / f"{job.id}.wrapper.json").exists()
    jobs.update_job(db, job.id, lifecycle=jobs.JobLifecycle.STARTING.value, failure_reason=None, finished_at=None)

    # Confirmed sandbox startup gate (3/4): kqueue registration failure closes the release pipe
    # without sending the release byte, so the trampoline aborts on EOF and the target never executes.
    reg_fail_marker = allowed_dir / "should_never_exec_on_reg_fail.txt"
    reg_fail_argv = [
        "python",
        "-c",
        "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('ran', encoding='utf-8')",
        str(reg_fail_marker),
    ]
    reg_fail_env = jobs_executor.build_job_environment(db, worker, ws, reg_fail_argv, cwd="subdir")
    reg_fail_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=reg_fail_env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(reg_fail_argv),
        agent=worker.id,
    )
    reg_fail_payload = {
        **reg_fail_req.to_dict(),
        "argv": reg_fail_argv,
        "env": dict(reg_fail_env.env),
        "policy_digest": reg_fail_env.policy_digest,
    }
    db.add_permission_request(
        worker.id, "one-use-reg-fail", json.dumps(reg_fail_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-reg-fail", answer="allow")
    approved_reg_fail = jobs_executor.authorize_job_launch(
        db, worker, ws, reg_fail_argv, cwd="subdir", approval_id="one-use-reg-fail"
    )
    assert approved_reg_fail.allowed
    real_wrapper_script = spawn._JOB_WRAPPER_SCRIPT
    monkeypatch.setattr(
        spawn,
        "_JOB_WRAPPER_SCRIPT",
        real_wrapper_script.replace(
            "kq.control([ev_reg], 0)",
            "raise OSError('simulated kqueue registration failure')",
        ),
    )
    with pytest.raises(RuntimeError, match="native shell"):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_reg_fail,
            spool_dir=str(tmp_path / "spool-reg-fail"),
        )
    monkeypatch.setattr(spawn, "_JOB_WRAPPER_SCRIPT", real_wrapper_script)
    refused_reg_fail = jobs.get_job(db, job.id)
    assert refused_reg_fail is not None and refused_reg_fail.lifecycle == jobs.JobLifecycle.REFUSED.value
    assert not reg_fail_marker.exists()
    assert not (tmp_path / "spool-reg-fail" / f"{job.id}.wrapper.json").exists()
    jobs.update_job(db, job.id, lifecycle=jobs.JobLifecycle.STARTING.value, failure_reason=None, finished_at=None)

    # Confirmed sandbox startup gate (4/4): deterministic interruption where the dying trampoline
    # closes the handshake FD BEFORE stdout closes and BEFORE exit is waitable, verified at the
    # wrapper's exact post-EOF startup decision point.
    tramp_fifo = allowed_dir / "tramp_hold.fifo"
    os.mkfifo(tramp_fifo)
    tramp_obs_file = allowed_dir / "tramp_post_eof_observation.txt"
    db.add_permission_request(
        worker.id, "one-use-pre-exec-kill", json.dumps(request_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-pre-exec-kill", answer="allow")
    approved_pre_exec_kill = jobs_executor.authorize_job_launch(
        db,
        worker,
        ws,
        probe_argv,
        cwd="subdir",
        approval_id="one-use-pre-exec-kill",
    )
    assert approved_pre_exec_kill.allowed
    real_trampoline = spawn._JOB_TRAMPOLINE_SCRIPT
    monkeypatch.setattr(
        spawn,
        "_JOB_TRAMPOLINE_SCRIPT",
        real_trampoline.replace(
            "os.execve(target[0], target, target_env)",
            (
                "os.close(fd)\n"
                f"    with open({str(tramp_fifo)!r}, 'rb') as _hf:\n"
                "        _hf.read(1)\n"
                "    os.kill(os.getpid(), signal.SIGKILL)"
            ),
        ),
    )
    monkeypatch.setattr(
        spawn,
        "_WRAPPER_POST_EOF_HOOK",
        (
            "assert child.poll() is None, 'child exited before post-EOF observation'\n"
            "rlist, _, _ = select.select([child.stdout.fileno()], [], [], 0.0)\n"
            "assert not rlist, 'stdout closed before post-EOF observation'\n"
            f"with open({str(tramp_obs_file)!r}, 'w', encoding='utf-8') as _of:\n"
            "    _of.write('alive-and-stdout-open-at-eof')\n"
            f"with open({str(tramp_fifo)!r}, 'wb') as _wf:\n"
            "    _wf.write(b'x')\n"
        ),
    )
    with pytest.raises(RuntimeError, match="native shell"):
        jobs_executor.launch_confined_job(
            db,
            job,
            approved_pre_exec_kill,
            spool_dir=str(tmp_path / "spool-pre-exec-kill"),
        )
    monkeypatch.setattr(spawn, "_WRAPPER_POST_EOF_HOOK", "")
    monkeypatch.setattr(spawn, "_JOB_TRAMPOLINE_SCRIPT", real_trampoline)
    assert tramp_obs_file.read_text(encoding="utf-8") == "alive-and-stdout-open-at-eof"
    refused_interrupted = jobs.get_job(db, job.id)
    assert refused_interrupted is not None and refused_interrupted.lifecycle == jobs.JobLifecycle.REFUSED.value
    assert not (tmp_path / "spool-pre-exec-kill" / f"{job.id}.wrapper.json").exists()
    jobs.update_job(db, job.id, lifecycle=jobs.JobLifecycle.STARTING.value, failure_reason=None, finished_at=None)

    # Admitted target that closes stdout/stderr BEFORE the wrapper's startup decision and stays
    # running returns from launch_confined_job synchronously without blocking on job exit.
    stdio_closed_fifo = allowed_dir / "stdio_closed.fifo"
    os.mkfifo(stdio_closed_fifo)
    closed_io_fifo = allowed_dir / "closed_io.fifo"
    os.mkfifo(closed_io_fifo)
    closed_io_obs_file = allowed_dir / "closed_io_obs.txt"
    closed_io_marker = allowed_dir / "closed_io_done.txt"
    closed_io_script = sub / "closed_io_target.py"
    closed_io_script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "os.close(1)\n"
        "os.close(2)\n"
        "with open(sys.argv[1], 'wb') as sf:\n"
        "    sf.write(b'1')\n"
        "with open(sys.argv[2], 'rb') as f:\n"
        "    f.read(1)\n"
        "Path(sys.argv[3]).write_text('finished-after-launch', encoding='utf-8')\n",
        encoding="utf-8",
    )
    closed_io_argv = [
        "python",
        str(closed_io_script),
        str(stdio_closed_fifo),
        str(closed_io_fifo),
        str(closed_io_marker),
    ]
    closed_io_env = jobs_executor.build_job_environment(db, worker, ws, closed_io_argv, cwd="subdir")
    closed_io_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=closed_io_env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(closed_io_argv),
        agent=worker.id,
    )
    closed_io_payload = {
        **closed_io_req.to_dict(),
        "argv": closed_io_argv,
        "env": dict(closed_io_env.env),
        "policy_digest": closed_io_env.policy_digest,
    }
    db.add_permission_request(
        worker.id, "one-use-closed-io", json.dumps(closed_io_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-closed-io", answer="allow")
    approved_closed_io = jobs_executor.authorize_job_launch(
        db, worker, ws, closed_io_argv, cwd="subdir", approval_id="one-use-closed-io"
    )
    assert approved_closed_io.allowed
    closed_io_job = jobs.add_job(
        db,
        jobs.Job(
            id="job-closed-io",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-closed-io",
            command_key="job:v1:closed-io",
            command_display="python closed_io_target.py",
            cwd="subdir",
            created_at=now,
            lifecycle=jobs.JobLifecycle.STARTING.value,
        ),
    )
    monkeypatch.setattr(
        spawn,
        "_WRAPPER_POST_EOF_HOOK",
        (
            f"with open({str(stdio_closed_fifo)!r}, 'rb') as _sf:\n"
            "    assert _sf.read(1) == b'1'\n"
            "rlist, _, _ = select.select([child.stdout.fileno()], [], [], 1.0)\n"
            "assert rlist and child.poll() is None\n"
            f"with open({str(closed_io_obs_file)!r}, 'w', encoding='utf-8') as _of:\n"
            "    _of.write('stdout-closed-while-running-before-decision')\n"
        ),
    )
    launched_closed_io = jobs_executor.launch_confined_job(
        db, closed_io_job, approved_closed_io, spool_dir=str(tmp_path / "spool-closed-io")
    )
    monkeypatch.setattr(spawn, "_WRAPPER_POST_EOF_HOOK", "")
    assert closed_io_obs_file.read_text(encoding="utf-8") == "stdout-closed-while-running-before-decision"
    assert not closed_io_marker.exists()
    with open(closed_io_fifo, "wb") as wf:
        wf.write(b"x")
    closed_io_status = jobs_executor.wait_for_wrapper(launched_closed_io)
    assert closed_io_status is not None and closed_io_status.exit_code == 0
    assert closed_io_marker.read_text(encoding="utf-8") == "finished-after-launch"

    # Fast target that legitimately execs and whose nonzero exit is ALREADY waitable before the
    # wrapper's startup decision still succeeds at launch and records its nonzero exit code.
    fast_nz_obs_file = allowed_dir / "fast_nz_obs.txt"
    fast_nz_argv = ["python", "-c", "raise SystemExit(7)"]
    fast_nz_env = jobs_executor.build_job_environment(db, worker, ws, fast_nz_argv, cwd="subdir")
    fast_nz_req = permissions.Request(
        "claude",
        "bash",
        "Bash",
        cwd=fast_nz_env.cwd,
        worktree=str(tmp_path.resolve()),
        repo_root=str(tmp_path.resolve()),
        command=permissions.lossless_job_command(fast_nz_argv),
        agent=worker.id,
    )
    fast_nz_payload = {
        **fast_nz_req.to_dict(),
        "argv": fast_nz_argv,
        "env": dict(fast_nz_env.env),
        "policy_digest": fast_nz_env.policy_digest,
    }
    db.add_permission_request(
        worker.id, "one-use-fast-nz", json.dumps(fast_nz_payload), "Ask first", channel="answered"
    )
    db.update_permission_request(worker.id, "one-use-fast-nz", answer="allow")
    approved_fast_nz = jobs_executor.authorize_job_launch(
        db, worker, ws, fast_nz_argv, cwd="subdir", approval_id="one-use-fast-nz"
    )
    assert approved_fast_nz.allowed
    fast_nz_job = jobs.add_job(
        db,
        jobs.Job(
            id="job-fast-nz",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-fast-nz",
            command_key="job:v1:fast-nz",
            command_display="python -c raise SystemExit(7)",
            cwd="subdir",
            created_at=now,
            lifecycle=jobs.JobLifecycle.STARTING.value,
        ),
    )
    monkeypatch.setattr(
        spawn,
        "_WRAPPER_POST_EOF_HOOK",
        (
            "assert child.wait() == 7 and child.poll() == 7\n"
            f"with open({str(fast_nz_obs_file)!r}, 'w', encoding='utf-8') as _of:\n"
            "    _of.write('exit-7-waitable-before-decision')\n"
        ),
    )
    launched_fast_nz = jobs_executor.launch_confined_job(
        db, fast_nz_job, approved_fast_nz, spool_dir=str(tmp_path / "spool-fast-nz")
    )
    monkeypatch.setattr(spawn, "_WRAPPER_POST_EOF_HOOK", "")
    assert fast_nz_obs_file.read_text(encoding="utf-8") == "exit-7-waitable-before-decision"
    fast_nz_status = jobs_executor.wait_for_wrapper(launched_fast_nz)
    assert fast_nz_status is not None and fast_nz_status.exit_code == 7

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
    assert probed["pythonpath"] == str(poison_dir)
    assert probed["site_loaded"] is True
    assert probed["child"] == {"write_denied": True, "read_denied": True, "net_denied": True}
    assert probed["descendant"] == {"write_denied": True, "read_denied": True, "net_denied": True}
    assert not outside_write.exists()
    assert not provider_write_denied.exists()
    assert not project_anchored_write_denied.exists()
