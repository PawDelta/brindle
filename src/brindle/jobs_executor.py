"""Job admission, environment construction, OS sandbox confinement, and wrapper control.

Task 1 owns the admission and launch region (lines 16-125).
Task 6 owns the wrapper probe, restart reconciliation, and one-step group termination region (lines 127-183).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from brindle.db import Agent, DB, Workspace
from brindle.jobs import Job


# === Task 1 region: Authorize and confine one launch ===

import fnmatch
import hashlib
import json
import os
import re
import secrets as stdlib_secrets
import shlex
import shutil
import stat
import sys
import threading
import time

from brindle import (autopilot, build_caches, guardrails, permissions, pidctl, providers, rule_checks, secrets, spawn,
                     workspaces)
from brindle.config import CONFIG_DIR, CONFIG_FILE, LOCAL_CONFIG_FILE, brindle_home, load_repo_config, user_config_path
from brindle.jobs import JobLifecycle
from brindle.profiles import ProfileError, load_profile

_SAFE_BASE_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR",
    "TERM", "COLORTERM", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
    "XDG_DATA_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy", "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "JAVA_HOME", "GOPATH", "GOROOT", "VOLTA_HOME", "CARGO_HOME", "RUSTUP_HOME",
})
_SAFE_BASE_PREFIXES = ("LC_", "PYENV_", "NVM_")
_FORBIDDEN_BRINDLE_ENV = frozenset({
    "BRINDLE_DAEMON_TOKEN", "BRINDLE_CLAUDE_BIN", "BRINDLE_CODEX_BIN",
    "BRINDLE_AGY_BIN", "BRINDLE_OPENCODE_BIN",
})
_SECRET_VALUE_ARG = re.compile(
    r"^(--?[A-Za-z0-9_-]*(?:token|secret|password|passwd|key|credential|auth)[A-Za-z0-9_-]*=)(.+)$",
    re.I,
)
_APPROVED_LAUNCH_TOKENS: set[tuple[object, ...]] = set()


@dataclass(frozen=True)
class JobEnvironment:
    """Resolved working directory, executable, argv, and sanitized environment for a job launch."""

    cwd: str
    relative_cwd: str
    executable: str
    argv: tuple[str, ...]
    env: Mapping[str, str]
    toolchain_group: str
    policy_digest: str
    redacted_display: str


@dataclass(frozen=True)
class SandboxPolicy:
    """Effective OS boundary required to launch a job on behalf of a worker."""

    provider: str
    platform: str
    worktree_root: str
    write_roots: tuple[str, ...] = ()
    write_scope_globs: tuple[str, ...] = ()
    cache_roots: tuple[str, ...] = ()
    read_denies: tuple[str, ...] = ()
    allow_network: bool = False
    enforceable: bool = True
    refusal_reason: str | None = None
    read_roots: tuple[str, ...] | None = None
    read_scope_globs: tuple[str, ...] = ()
    write_denies: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdmissionResult:
    """Outcome of evaluating a job launch request against command and sandbox policies."""

    allowed: bool
    reason: str | None = None
    policy_digest: str = ""
    environment: JobEnvironment | None = None
    sandbox: SandboxPolicy | None = None
    approval_request_id: str | None = None
    missing_dependencies: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class LaunchedProcess:
    """Verified process group, wrapper, and private log identifiers produced at job start."""

    wrapper_id: str
    wrapper_state_path: str
    pid: int
    pgid: int
    process_created_at: float
    boot_id: str
    log_path: str
    log_inode: int
    started_at: float


def _is_forbidden_job_env(name: str, extra_provider_creds: set[str]) -> bool:
    if (
        name in _FORBIDDEN_BRINDLE_ENV
        or name in extra_provider_creds
        or name in secrets.PERSONAL_KEYS
        or name in secrets.CLAUDE_TLS_CLIENT
        or secrets.is_job_secret(name)
        or secrets.secret_looking(name)
        or name.startswith(secrets._PROVIDER_PREFIXES)
    ):
        return True
    return False


def _classify_toolchain(prog: str) -> str:
    base = os.path.basename(prog).lower()
    if base in ("python", "python3", "pytest", "uv", "pip", "pip3", "ruff", "mypy") or base.startswith("python3."):
        return "python"
    if base in ("node", "npm", "pnpm", "yarn", "npx", "vitest", "jest", "tsc", "bun"):
        return "node"
    if base in ("cargo", "rustc", "rustup"):
        return "rust"
    if base == "go":
        return "go"
    return "system"


def _redact_command_display(argv: Sequence[str], worktree_root: str) -> str:
    real_wt = os.path.realpath(worktree_root)
    parts: list[str] = []
    for raw in argv:
        token = str(raw)
        m = _SECRET_VALUE_ARG.match(token)
        if m:
            parts.append(f"{m.group(1)}<redacted>")
            continue
        if "=" in token and not token.startswith("-"):
            k, _, _ = token.partition("=")
            if secrets.secret_looking(k):
                parts.append(f"{k}=<redacted>")
                continue
        if os.path.isabs(token):
            real_tok = os.path.realpath(token)
            if real_tok == real_wt:
                token = "."
            elif real_tok.startswith(real_wt + os.sep):
                token = os.path.relpath(real_tok, real_wt).replace(os.sep, "/")
        parts.append(token)
    return " ".join(parts)


def resolve_job_cwd(workspace_path: str, relative_cwd: str | None = None) -> str:
    """Resolve and confine ``relative_cwd`` inside the canonical ``workspace_path``."""
    if not workspace_path or not isinstance(workspace_path, str) or "\x00" in workspace_path:
        raise ValueError("workspace_path must be a non-empty string")
    root = os.path.realpath(workspace_path)
    if not os.path.isdir(root):
        raise ValueError(f"workspace path does not exist: {workspace_path!r}")
    rel = "." if relative_cwd is None else str(relative_cwd).strip()
    if "\x00" in rel:
        raise ValueError("relative_cwd contains null byte")
    if not rel or rel == ".":
        return root
    candidate = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(root, rel))
    if candidate != root and not candidate.startswith(root + os.sep):
        raise ValueError(f"cwd {relative_cwd!r} escapes workspace {workspace_path!r}")
    if not os.path.isdir(candidate):
        raise ValueError(f"cwd {relative_cwd!r} does not exist inside workspace {workspace_path!r}")
    return candidate


def build_job_environment(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    argv: Sequence[str],
    cwd: str | None = None,
) -> JobEnvironment:
    """Build a clean job environment from trusted workspace launch data and resolve the executable on PATH."""
    if isinstance(argv, (str, bytes)) or not argv or not all(isinstance(x, str) and "\x00" not in x for x in argv):
        raise ValueError("argv must be a non-empty sequence of strings")
    raw_prog = argv[0].strip()
    if not raw_prog:
        raise ValueError("argv[0] must not be empty")
    resolved_cwd = resolve_job_cwd(workspace.path, cwd)
    worktree_root = os.path.realpath(workspace.path)
    relative_cwd = (
        "."
        if resolved_cwd == worktree_root
        else os.path.relpath(resolved_cwd, worktree_root).replace(os.sep, "/")
    )
    try:
        profile = guardrails.effective(load_profile(agent.profile, workspace.repo_root))
    except (KeyError, ProfileError):
        profile = None
    try:
        cfg = load_repo_config(workspace.repo_root) if workspace.repo_root else None
    except Exception:  # noqa: BLE001
        cfg = None

    provider_creds: set[str] = set()
    for p_name in ("claude", "codex", "antigravity", "opencode"):
        provider_creds |= set(secrets.provider_credentials(p_name))
    if profile is not None and profile.api_key_env:
        provider_creds.add(profile.api_key_env)

    clean_env: dict[str, str] = {}
    for k, v in os.environ.items():
        if _is_forbidden_job_env(k, provider_creds):
            continue
        if k in _SAFE_BASE_ENV or k.startswith(_SAFE_BASE_PREFIXES):
            clean_env[k] = v

    allow_patterns = (
        list(profile.env_allow)
        if (profile is not None and profile.env_allow is not None)
        else (list(cfg.agent_env) if cfg is not None else [])
    )
    for k, v in os.environ.items():
        if _is_forbidden_job_env(k, provider_creds) or k in clean_env:
            continue
        if any(k == pat or fnmatch.fnmatchcase(k, pat) for pat in allow_patterns):
            clean_env[k] = v

    if profile is not None and profile.env:
        for k, v in profile.env.items():
            if _is_forbidden_job_env(k, provider_creds):
                continue
            if (
                profile.env_allow is None
                or k in _SAFE_BASE_ENV
                or any(k == pat or fnmatch.fnmatchcase(k, pat) for pat in profile.env_allow)
            ):
                clean_env[k] = str(v)

    session_root = workspace.session_root
    env_cfg = cfg
    if cfg is not None and (session_root or agent.parent_id):
        try:
            setup_deps = workspaces.config_for(db, workspace).setup_deps
        except ValueError:
            setup_deps = False
        if setup_deps and not session_root:
            session_root = autopilot.root_of(db, agent.id)
        env_cfg = replace(cfg, setup_deps=setup_deps)
    workspace_env = workspaces.workspace_env(workspace, env_cfg, session_root=session_root)
    for k, v in workspace_env.items():
        if not _is_forbidden_job_env(k, provider_creds):
            clean_env[k] = str(v)
    if workspace.repo_root and os.path.isdir(workspace.repo_root):
        try:
            eff_cfg = cfg or load_repo_config(workspace.repo_root)
            for k, v in build_caches.env(workspace.repo_root, eff_cfg).items():
                if not _is_forbidden_job_env(k, provider_creds):
                    clean_env.setdefault(k, str(v))
        except Exception:  # noqa: BLE001
            pass

    clean_env["BRINDLE_AGENT_ID"] = agent.id
    clean_env["PWD"] = resolved_cwd
    clean_env.setdefault("HOME", os.path.expanduser("~"))
    clean_env.setdefault("PYTEST_XDIST_AUTO_NUM_WORKERS", os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS", "2"))

    base_path = clean_env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
    venv_bin = None if "VIRTUAL_ENV" in workspace_env else providers.worktree_venv_bin(workspace.path)
    if venv_bin:
        path_parts = [venv_bin, *[p for p in base_path.split(os.pathsep) if p and p != venv_bin]]
        clean_env["PATH"] = os.pathsep.join(path_parts)
        clean_env.setdefault("VIRTUAL_ENV", os.path.dirname(venv_bin))
    else:
        clean_env["PATH"] = base_path

    resolved_exe = ""
    if "/" in raw_prog or (os.sep != "/" and os.sep in raw_prog):
        candidate = os.path.abspath(
            raw_prog if os.path.isabs(raw_prog) else os.path.join(resolved_cwd, raw_prog)
        )
        real_cand = os.path.realpath(candidate)
        approved_dirs = [os.path.realpath(d) for d in clean_env["PATH"].split(os.pathsep) if d]
        abs_wt = os.path.abspath(workspace.path)
        in_wt = (
            candidate == abs_wt
            or candidate.startswith(abs_wt + os.sep)
            or real_cand == worktree_root
            or real_cand.startswith(worktree_root + os.sep)
        )
        in_path = any(real_cand == d or real_cand.startswith(d + os.sep) for d in approved_dirs)
        if (in_wt or in_path) and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            resolved_exe = candidate
    else:
        found = shutil.which(raw_prog, path=clean_env["PATH"])
        if found:
            resolved_exe = found

    caller_argv = tuple(str(a) for a in argv)
    toolchain = _classify_toolchain(raw_prog)
    display = _redact_command_display(caller_argv, worktree_root)
    digest_payload = json.dumps(
        {
            "agent_id": agent.id,
            "profile": agent.profile,
            "provider": agent.provider,
            "workspace_id": workspace.id,
            "worktree_root": worktree_root,
            "cwd": resolved_cwd,
            "relative_cwd": relative_cwd,
            "executable": resolved_exe,
            "executable_realpath": os.path.realpath(resolved_exe) if resolved_exe else "",
            "argv": list(caller_argv),
            "env": dict(sorted(clean_env.items())),
            "toolchain": toolchain,
        },
        sort_keys=True,
    )
    policy_digest = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()
    return JobEnvironment(
        cwd=resolved_cwd,
        relative_cwd=relative_cwd,
        executable=resolved_exe,
        argv=caller_argv,
        env=clean_env,
        toolchain_group=toolchain,
        policy_digest=policy_digest,
        redacted_display=display,
    )


def derive_sandbox_policy(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    environment: JobEnvironment,
) -> SandboxPolicy:
    """Derive an OS-enforceable sandbox policy from the worker's effective permissions and write_scope."""
    provider = agent.provider
    platform = sys.platform
    worktree_root = os.path.realpath(workspace.path)

    if not os.path.isdir(worktree_root):
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            enforceable=False,
            refusal_reason="worktree root does not exist; run this command in the worker's native shell",
        )
    launcher, launcher_err = spawn.trusted_sandbox_launcher(platform)
    if launcher is None:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            enforceable=False,
            refusal_reason=launcher_err,
        )

    prov_policy = providers.job_provider_sandbox_policy(
        provider, worktree_root, workspace.repo_root
    )
    if not prov_policy.enforceable:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            enforceable=False,
            refusal_reason=prov_policy.reason,
        )

    try:
        profile = guardrails.effective(load_profile(agent.profile, workspace.repo_root))
    except (KeyError, ProfileError) as exc:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            enforceable=False,
            refusal_reason=f"profile {agent.profile!r} cannot be loaded ({exc}); run in the worker's native shell",
        )

    w_globs = guardrails.write_scope(profile)
    w_roots, w_err = guardrails.resolve_scope_roots(worktree_root, w_globs)
    if w_err is not None:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            write_scope_globs=tuple(w_globs or ()),
            enforceable=False,
            refusal_reason=w_err,
        )
    if w_globs is None and profile.add_dirs:
        extra_dirs = [os.path.realpath(d) for d in profile.add_dirs if os.path.isdir(d)]
        w_roots = tuple(dict.fromkeys([*w_roots, *extra_dirs]))

    r_globs = guardrails.read_scope(profile)
    r_roots, r_err = guardrails.resolve_scope_roots(worktree_root, r_globs)
    if r_err is not None:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            write_roots=w_roots,
            write_scope_globs=tuple(w_globs or ()),
            read_scope_globs=tuple(r_globs or ()),
            enforceable=False,
            refusal_reason=r_err,
        )
    resolved_read_roots = r_roots if r_globs is not None else None

    if workspace.repo_root:
        _, prot_err = rule_checks.org_protected_paths(workspace.repo_root)
        if prot_err is not None:
            return SandboxPolicy(
                provider=provider,
                platform=platform,
                worktree_root=worktree_root,
                write_roots=w_roots,
                write_scope_globs=tuple(w_globs or ()),
                read_roots=resolved_read_roots,
                read_scope_globs=tuple(r_globs or ()),
                enforceable=False,
                refusal_reason=f"{prot_err}; run in the worker's native shell",
            )

    base_denies, deny_err = permissions.job_read_deny_paths(workspace.repo_root, worktree_root, profile)
    if deny_err is not None:
        return SandboxPolicy(
            provider=provider,
            platform=platform,
            worktree_root=worktree_root,
            write_roots=w_roots,
            write_scope_globs=tuple(w_globs or ()),
            read_roots=resolved_read_roots,
            read_scope_globs=tuple(r_globs or ()),
            enforceable=False,
            refusal_reason=deny_err,
        )

    if prov_policy.read_only:
        w_roots = ()
        cache_roots: tuple[str, ...] = ()
    else:
        cache_roots = providers.job_writable_cache_roots(worktree_root, workspace.repo_root)
        if w_globs is None:
            try:
                git_dirs = tuple(providers._worktree_git_dirs(worktree_root))
            except Exception:  # noqa: BLE001
                git_dirs = ()
            cache_roots = tuple(dict.fromkeys([*cache_roots, *git_dirs]))

    read_denies = tuple(dict.fromkeys([*base_denies, *prov_policy.read_denies]))
    write_denies = tuple(dict.fromkeys(prov_policy.write_denies))

    return SandboxPolicy(
        provider=provider,
        platform=platform,
        worktree_root=worktree_root,
        write_roots=w_roots,
        write_scope_globs=tuple(w_globs or ()),
        cache_roots=cache_roots,
        read_denies=read_denies,
        allow_network=False,
        enforceable=True,
        refusal_reason=None,
        read_roots=resolved_read_roots,
        read_scope_globs=tuple(r_globs or ()),
        write_denies=write_denies,
    )


def _compute_admission_digest(env: JobEnvironment, sandbox: SandboxPolicy) -> str:
    payload = json.dumps(
        {
            "env_digest": env.policy_digest,
            "provider": sandbox.provider,
            "platform": sandbox.platform,
            "worktree_root": sandbox.worktree_root,
            "write_roots": list(sandbox.write_roots),
            "write_scope_globs": list(sandbox.write_scope_globs),
            "cache_roots": list(sandbox.cache_roots),
            "read_denies": list(sandbox.read_denies),
            "read_roots": list(sandbox.read_roots) if sandbox.read_roots is not None else None,
            "read_scope_globs": list(sandbox.read_scope_globs),
            "write_denies": list(sandbox.write_denies),
            "allow_network": sandbox.allow_network,
            "enforceable": sandbox.enforceable,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evaluate_command_decisions(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    raw_argv: Sequence[str],
    env: JobEnvironment,
    worktree_root: str,
) -> tuple[permissions.Decision, permissions.Decision, list[permissions.Rule], list[str] | None, str]:
    profile = guardrails.effective(load_profile(agent.profile, workspace.repo_root))
    try:
        cfg = load_repo_config(workspace.repo_root) if workspace.repo_root else None
    except Exception:  # noqa: BLE001
        cfg = None
    rules = [
        *permissions.all_rules(workspace.repo_root),
        *permissions.profile_rules(profile),
        *permissions.profile_bash_allows(profile),
    ]
    checks = list(cfg.checks or []) if cfg is not None else None
    session = autopilot.root_of(db, agent.id)
    repo_root = os.path.realpath(workspace.repo_root) if workspace.repo_root else ""
    exec_argv = (env.executable, *(str(a) for a in raw_argv[1:])) if env.executable else tuple(str(a) for a in raw_argv)
    raw_cmd = permissions.lossless_job_command(tuple(str(a) for a in raw_argv))
    res_cmd = permissions.lossless_job_command(exec_argv)
    req_raw = permissions.Request(
        agent.provider,
        "bash",
        "Bash",
        cwd=env.cwd,
        worktree=worktree_root,
        repo_root=repo_root,
        command=raw_cmd,
        agent=agent.id,
    )
    req_res = permissions.Request(
        agent.provider,
        "bash",
        "Bash",
        cwd=env.cwd,
        worktree=worktree_root,
        repo_root=repo_root,
        command=res_cmd,
        agent=agent.id,
    )
    dec_raw = permissions.decide(req_raw, checks=checks, rules=rules, unmatched="ask", session=session, spend=False)
    dec_res = permissions.decide(req_res, checks=checks, rules=rules, unmatched="ask", session=session, spend=False)
    return dec_raw, dec_res, rules, checks, session


def authorize_job_launch(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    argv: Sequence[str],
    cwd: str | None = None,
    *,
    approval_id: str | None = None,
) -> AdmissionResult:
    """Authorize ``argv`` and ``cwd`` against org, person, repo, and profile command policies plus sandbox confinement."""
    if agent is None or workspace is None:
        return AdmissionResult(allowed=False, reason="missing caller agent or workspace")
    db_agent = db.get_agent(agent.id)
    db_ws = db.get_workspace(workspace.id)
    if (
        db_agent is None
        or db_ws is None
        or db_agent.workspace_id != db_ws.id
        or db_agent.profile != agent.profile
        or db_agent.provider != agent.provider
        or db_agent.status in ("done", "paused")
        or db_agent.dismissed_at is not None
        or os.path.realpath(db_ws.path) != os.path.realpath(workspace.path)
    ):
        return AdmissionResult(
            allowed=False,
            reason="caller agent or workspace ownership verification failed; run in the worker's native shell",
        )

    argv_list = () if isinstance(argv, (str, bytes)) else tuple(str(a) for a in argv)
    if err := permissions.validate_job_argv(argv_list):
        return AdmissionResult(allowed=False, reason=err)

    try:
        env = build_job_environment(db, db_agent, db_ws, argv_list, cwd=cwd)
    except ValueError as exc:
        return AdmissionResult(allowed=False, reason=f"{exc}; run in the worker's native shell")

    sandbox = derive_sandbox_policy(db, db_agent, db_ws, env)
    if not sandbox.enforceable:
        return AdmissionResult(
            allowed=False,
            reason=sandbox.refusal_reason or "OS sandbox boundary cannot be enforced; run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
        )

    if not env.executable:
        return AdmissionResult(
            allowed=False,
            reason=f"executable {argv_list[0]!r} not found on approved job PATH; run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
            missing_dependencies=(str(argv_list[0]),),
        )

    try:
        dec_raw, dec_res, rules, checks, session = _evaluate_command_decisions(
            db, db_agent, db_ws, argv_list, env, sandbox.worktree_root
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        return AdmissionResult(
            allowed=False,
            reason=f"permission policy evaluation failed ({exc}); run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
        )

    if dec_raw.decision == "deny":
        return AdmissionResult(
            allowed=False,
            reason=f"{dec_raw.reason}; run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
        )
    if dec_res.decision == "deny":
        return AdmissionResult(
            allowed=False,
            reason=f"{dec_res.reason}; run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
        )

    policy_digest = _compute_admission_digest(env, sandbox)

    if approval_id is not None:
        exec_argv = (env.executable, *argv_list[1:])
        lossless_raw = permissions.lossless_job_command(argv_list)
        lossless_res = permissions.lossless_job_command(exec_argv)
        valid_commands = {lossless_raw, lossless_res}
        real_repo_root = os.path.realpath(db_ws.repo_root) if db_ws.repo_root else ""

        def _matches_one_use(row) -> bool:
            if row["agent_id"] != db_agent.id or row["tool_use_id"] != approval_id:
                return False
            if row["channel"] != "answered" or row["answer"] not in (
                "allow",
                "allow_once",
                "allow_always",
                "supervisor_allow",
            ):
                return False
            try:
                raw_data = json.loads(row["request"])
                if not isinstance(raw_data, dict):
                    return False
                stored_req = permissions.Request.from_dict(raw_data)
            except (ValueError, TypeError, KeyError):
                return False
            if stored_req.kind != "bash" or stored_req.command not in valid_commands:
                return False
            if not stored_req.cwd or os.path.realpath(stored_req.cwd) != env.cwd:
                return False
            if stored_req.agent != db_agent.id:
                return False
            if not stored_req.worktree or os.path.realpath(stored_req.worktree) != sandbox.worktree_root:
                return False
            if real_repo_root and (
                not stored_req.repo_root or os.path.realpath(stored_req.repo_root) != real_repo_root
            ):
                return False
            if "argv" in raw_data:
                if not isinstance(raw_data["argv"], list) or tuple(str(x) for x in raw_data["argv"]) not in (
                    argv_list,
                    exec_argv,
                ):
                    return False
            if "env" not in raw_data and "policy_digest" not in raw_data:
                return False
            if "env" in raw_data:
                if not isinstance(raw_data["env"], dict) or {
                    str(k): str(v) for k, v in raw_data["env"].items()
                } != dict(env.env):
                    return False
            if "policy_digest" in raw_data and str(raw_data["policy_digest"]) not in (
                env.policy_digest,
                policy_digest,
            ):
                return False
            return True

        consumed = db.pop_permission_request(db_agent.id, _matches_one_use)
        if consumed is None:
            return AdmissionResult(
                allowed=False,
                reason=(
                    f"one-use approval {approval_id!r} is missing, mismatched, or already consumed; "
                    "run in the worker's native shell"
                ),
                environment=env,
                sandbox=sandbox,
            )
        _APPROVED_LAUNCH_TOKENS.add(
            (
                db_agent.id,
                db_ws.id,
                approval_id,
                env.argv,
                env.executable,
                env.cwd,
                tuple(sorted(env.env.items())),
                policy_digest,
            )
        )
        return AdmissionResult(
            allowed=True,
            reason="approved by one-use permission request",
            policy_digest=policy_digest,
            environment=env,
            sandbox=sandbox,
            approval_request_id=approval_id,
        )

    if dec_raw.decision != "allow" and dec_res.decision != "allow":
        return AdmissionResult(
            allowed=False,
            reason=f"{dec_raw.reason}; run in the worker's native shell",
            environment=env,
            sandbox=sandbox,
        )

    chosen_dec = dec_raw if dec_raw.decision == "allow" else dec_res
    if chosen_dec.saved is not None:
        repo_root = os.path.realpath(db_ws.repo_root) if db_ws.repo_root else ""
        exec_argv = (env.executable, *argv_list[1:])
        chosen_cmd = (
            permissions.lossless_job_command(argv_list)
            if dec_raw.decision == "allow"
            else permissions.lossless_job_command(exec_argv)
        )
        req_spend = permissions.Request(
            db_agent.provider,
            "bash",
            "Bash",
            cwd=env.cwd,
            worktree=sandbox.worktree_root,
            repo_root=repo_root,
            command=chosen_cmd,
            agent=db_agent.id,
        )
        spent = permissions.decide(
            req_spend,
            checks=checks,
            rules=rules,
            unmatched="ask",
            session=session,
            spend=True,
        )
        if spent.decision != "allow":
            return AdmissionResult(
                allowed=False,
                reason=f"{spent.reason}; run in the worker's native shell",
                environment=env,
                sandbox=sandbox,
            )

    return AdmissionResult(
        allowed=True,
        reason=chosen_dec.reason,
        policy_digest=policy_digest,
        environment=env,
        sandbox=sandbox,
        approval_request_id=None,
    )


def _protected_write_paths(worktree_root: str, repo_root: str, spool_root: str) -> tuple[str, ...]:
    paths = [
        str(user_config_path()),
        str(permissions.store_path()),
        os.path.join(worktree_root, CONFIG_DIR),
        os.path.join(worktree_root, ".git", "hooks"),
        os.path.join(worktree_root, ".git", "config"),
        os.path.join(worktree_root, ".agents"),
        spool_root,
    ]
    if repo_root:
        paths.extend([
            str(permissions.repo_rules_path(repo_root)),
            os.path.join(repo_root, CONFIG_DIR, CONFIG_FILE),
            os.path.join(repo_root, CONFIG_DIR, LOCAL_CONFIG_FILE),
            os.path.join(repo_root, ".git", "hooks"),
            os.path.join(repo_root, ".git", "config"),
        ])
    return tuple(dict.fromkeys(paths))


def launch_confined_job(
    db: DB,
    job: Job,
    admission: AdmissionResult,
    *,
    spool_dir: str | None = None,
) -> LaunchedProcess:
    """Re-verify policy at launch and start ``job`` in a dedicated process group inside the OS sandbox boundary."""
    if (
        admission is None
        or not admission.allowed
        or admission.environment is None
        or admission.sandbox is None
        or not admission.sandbox.enforceable
    ):
        reason = (
            admission.reason
            if admission and admission.reason
            else (admission.sandbox.refusal_reason if admission and admission.sandbox else None)
        )
        raise PermissionError(reason or "job launch is not authorized or sandbox is not enforceable")

    agent = db.get_agent(job.owner_agent_id)
    workspace = db.get_workspace(job.workspace_id)
    if (
        agent is None
        or workspace is None
        or agent.workspace_id != workspace.id
        or agent.status in ("done", "paused")
        or agent.dismissed_at is not None
    ):
        raise PermissionError("job owner or workspace is no longer active at launch")

    resolved_cwd = resolve_job_cwd(workspace.path, job.cwd)
    if resolved_cwd != admission.environment.cwd:
        raise PermissionError("job working directory changed between admission and launch")

    live_env = build_job_environment(db, agent, workspace, admission.environment.argv, cwd=job.cwd)
    if (
        not live_env.executable
        or live_env.executable != admission.environment.executable
        or os.path.realpath(live_env.executable) != os.path.realpath(admission.environment.executable)
        or live_env.argv != admission.environment.argv
        or dict(live_env.env) != dict(admission.environment.env)
        or live_env.policy_digest != admission.environment.policy_digest
    ):
        raise PermissionError("resolved job environment or executable changed between admission and launch")

    live_sandbox = derive_sandbox_policy(db, agent, workspace, live_env)
    live_digest = _compute_admission_digest(live_env, live_sandbox)
    if (
        not live_sandbox.enforceable
        or live_sandbox.write_roots != admission.sandbox.write_roots
        or live_sandbox.write_scope_globs != admission.sandbox.write_scope_globs
        or live_sandbox.cache_roots != admission.sandbox.cache_roots
        or live_sandbox.read_denies != admission.sandbox.read_denies
        or live_sandbox.read_roots != admission.sandbox.read_roots
        or live_sandbox.read_scope_globs != admission.sandbox.read_scope_globs
        or live_sandbox.write_denies != admission.sandbox.write_denies
        or live_sandbox.allow_network != admission.sandbox.allow_network
        or live_digest != admission.policy_digest
    ):
        raise PermissionError(live_sandbox.refusal_reason or "sandbox policy changed or became unenforceable at launch")

    dec_raw, dec_res, _, _, _ = _evaluate_command_decisions(
        db, agent, workspace, admission.environment.argv, live_env, live_sandbox.worktree_root
    )
    if dec_raw.decision == "deny" or dec_res.decision == "deny":
        deny_reason = dec_raw.reason if dec_raw.decision == "deny" else dec_res.reason
        raise PermissionError(f"command denied at launch re-check: {deny_reason}")

    if admission.approval_request_id is not None:
        token = (
            agent.id,
            workspace.id,
            admission.approval_request_id,
            live_env.argv,
            live_env.executable,
            live_env.cwd,
            tuple(sorted(live_env.env.items())),
            live_digest,
        )
        if token not in _APPROVED_LAUNCH_TOKENS:
            raise PermissionError(
                f"one-use approval {admission.approval_request_id!r} was not granted or was already consumed"
            )
        _APPROVED_LAUNCH_TOKENS.discard(token)
    elif dec_raw.decision != "allow" and dec_res.decision != "allow":
        raise PermissionError(f"command is no longer allowed at launch re-check: {dec_raw.reason}")

    spool_root = (
        os.path.realpath(spool_dir)
        if spool_dir
        else str((brindle_home() / "jobs" / "spool" / job.id).resolve())
    )
    os.makedirs(spool_root, mode=0o700, exist_ok=True)
    wrapper_id = job.wrapper_id or f"wrap-{job.id}-{stdlib_secrets.token_hex(6)}"
    wrapper_state_path = os.path.join(spool_root, f"{job.id}.wrapper.json")
    log_path = os.path.join(spool_root, f"{job.id}.log")

    protected_writes = _protected_write_paths(
        live_sandbox.worktree_root,
        os.path.realpath(workspace.repo_root) if workspace.repo_root else "",
        spool_root,
    )
    write_denies = tuple(dict.fromkeys([*live_sandbox.write_denies, *protected_writes]))
    effective_read_denies = tuple(
        dict.fromkeys([*live_sandbox.read_denies, spool_root, wrapper_state_path])
    )
    exec_argv = (live_env.executable, *live_env.argv[1:])
    sandboxed_argv = spawn.sandbox_command(
        exec_argv,
        platform=live_sandbox.platform,
        worktree_root=live_sandbox.worktree_root,
        write_roots=live_sandbox.write_roots,
        cache_roots=live_sandbox.cache_roots,
        read_denies=effective_read_denies,
        read_roots=live_sandbox.read_roots,
        write_denies=write_denies,
        allow_network=live_sandbox.allow_network,
    )

    started_at = time.time()

    def _persist_wrapper_identity(identity: dict) -> None:
        # A startup recovery that settled this job first wins: the wrapper is
        # then never released, so no job work starts behind a terminal row.
        with db.tx():
            current = db.get_job(job.id)
            if current is not None:
                if current.is_terminal:
                    raise RuntimeError("Job settled before wrapper release")
                db.update_job(
                    job.id, wrapper_id=wrapper_id, wrapper_state_path=wrapper_state_path,
                    log_path=log_path, started_at=started_at, **identity,
                )

    # While this launch owns the outcome, a sweep must not settle the job as
    # lost: a wrapper that dies during startup is this launch's refusal.
    with _IN_FLIGHT_LOCK:
        _LAUNCHING.add(job.id)
    try:
        info = spawn.start_job_wrapper(
            sandboxed_argv,
            wrapper_id=wrapper_id,
            wrapper_state_path=wrapper_state_path,
            log_path=log_path,
            cwd=live_env.cwd,
            env=live_env.env,
            before_release=_persist_wrapper_identity,
        )
    except spawn.JobWrapperLaunchUncertain:
        raise
    except Exception as exc:
        with db.tx():
            current = db.get_job(job.id)
            if current is not None and not current.is_terminal:
                db.update_job(
                    job.id,
                    policy_digest=admission.policy_digest,
                    lifecycle=JobLifecycle.REFUSED.value,
                    failure_reason=str(exc),
                    finished_at=time.time(),
                )
        raise
    finally:
        with _IN_FLIGHT_LOCK:
            _LAUNCHING.discard(job.id)
    launched = LaunchedProcess(
        wrapper_id=wrapper_id,
        wrapper_state_path=wrapper_state_path,
        pid=int(info["pid"]),
        pgid=int(info["pgid"]),
        process_created_at=float(info["process_created_at"]),
        boot_id=str(info["boot_id"]),
        log_path=log_path,
        log_inode=int(info["log_inode"]),
        started_at=started_at,
    )
    with db.tx():
        current = db.get_job(job.id)
        if current is not None and not current.is_terminal:
            db.update_job(
                job.id, policy_digest=admission.policy_digest, pgid=launched.pgid,
                log_inode=launched.log_inode, lifecycle=JobLifecycle.RUNNING.value,
            )
    return launched


def read_wrapper_state(job_or_path: Job | str) -> WrapperStatus | None:
    """Read a job wrapper's control record from disk without requiring Task 6's reconciliation hooks."""
    state_path = job_or_path if isinstance(job_or_path, str) else (job_or_path.wrapper_state_path or "")
    return _observe_wrapper_record(state_path)[1]


def _observe_wrapper_record(state_path: str) -> tuple[bool, WrapperStatus | None]:
    """One read of the record: whether it existed, and its parsed state if valid.

    The wrapper replaces the record atomically, so an opened file is one
    whole version and "absent" and "invalid" come from the same observation."""
    if not state_path:
        return False, None
    try:
        # Non-blocking, so a FIFO or device at the path can't stall recovery
        # inside its transaction; only a regular file is a record.
        fd = os.open(state_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))   # Windows has no FIFOs to stall on
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True, None
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError:
        return True, None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
        return True, _parse_wrapper_state(data) if isinstance(data, dict) else None
    except (TypeError, ValueError, OverflowError):   # UnicodeDecodeError is a ValueError
        return True, None


def _parse_wrapper_state(data: dict) -> WrapperStatus:
    return WrapperStatus(
        wrapper_id=str(data.get("wrapper_id") or ""),
        verified=bool(data.get("wrapper_id") and data.get("pid") and data.get("pgid")),
        running=bool(data.get("running", False)),
        pid=int(data["pid"]) if data.get("pid") is not None else None,
        pgid=int(data["pgid"]) if data.get("pgid") is not None else None,
        process_created_at=float(data["process_created_at"]) if data.get("process_created_at") is not None else None,
        boot_id=str(data["boot_id"]) if data.get("boot_id") is not None else None,
        exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else None,
        term_signal=int(data["term_signal"]) if data.get("term_signal") is not None else None,
        finished_at=float(data["finished_at"]) if data.get("finished_at") is not None else None,
        reason=str(data["reason"]) if data.get("reason") is not None else None,
        group_killed=data.get("group_killed") is True,
        claim_id=data.get("claim_id"),
        control_socket=data["control_socket"] if isinstance(data.get("control_socket"), str) else None,
        control_key=data["control_key"] if isinstance(data.get("control_key"), str) else None,
        log_inode=int(data["log_inode"]) if data.get("log_inode") is not None else None,
    )


def wait_for_wrapper(launched: LaunchedProcess, max_wait: float = 10.0) -> WrapperStatus | None:
    """Wait for ``launched``'s wrapper completion event and return its final ``WrapperStatus``."""
    spawn.wait_job_wrapper(launched.wrapper_id, max_wait=max_wait)
    try:
        return probe_wrapper_status(launched.wrapper_state_path)  # type: ignore[arg-type]
    except (NotImplementedError, AttributeError, TypeError):
        return read_wrapper_state(launched.wrapper_state_path)


# === Task 6 region: One-step kill and recovery ===

# Claim / wrapper evidence                  Action
# None / verified live control              Commit claim, then deliver it
# Open, delivering here / no outcome        Leave the in-flight delivery alone
# Open, not delivering / verified control   Deliver the same claim again
# Open / no outcome, no control             Keep claim open
# Open / matching group_killed record       Commit killed
# Any / verified exit status                Commit succeeded or failed
# Launching here / no outcome               Leave it to the launch
# Any / wrapper proven gone, no outcome     Commit lost
# Starting / live wrapper, no record yet    Wait: it publishes or exits
# Open / live wrapper, unverifiable         Keep open: the wrapper settles it
# None / live wrapper, record or log
#       identity can't be verified          Commit lost (wakes a matching wait)
# Starting / verified record and log        Commit running
# Terminal                                  Return existing result
#
# A claim is never replaced, only cleared with the terminal row, so a
# group_killed record always names the claim the row holds. The wrapper
# signals its anchored group at most once whatever claim deliveries arrive,
# so delivering one claim again (after a transport error or a daemon restart
# between commit and delivery) cannot signal twice or misattribute the
# outcome. tests/test_jobs_kill.py starts with the list of interleavings.

_IN_FLIGHT_LOCK = threading.Lock()
_LAUNCHING: set[str] = set()
_DELIVERING: set[str] = set()

@dataclass(frozen=True)
class WrapperStatus:
    """Verified state reported by the job wrapper's control record."""

    wrapper_id: str
    verified: bool
    running: bool
    pid: int | None = None
    pgid: int | None = None
    process_created_at: float | None = None
    boot_id: str | None = None
    exit_code: int | None = None
    term_signal: int | None = None
    finished_at: float | None = None
    reason: str | None = None
    group_killed: bool = False
    claim_id: str | None = None
    control_socket: str | None = None
    control_key: str | None = field(default=None, repr=False)
    log_inode: int | None = None
    record_present: bool = True


@dataclass(frozen=True)
class KillOutcome:
    """Result of a one-step group termination request against an owned job."""

    job_id: str
    killed: bool
    already_terminal: bool
    lifecycle: str
    exit_code: int | None = None
    term_signal: int | None = None
    reason: str | None = None


def probe_wrapper_status(job: Job) -> WrapperStatus:
    """Inspect ``job``'s trusted wrapper record and verify boot, process creation, and group identity."""
    present, state = _observe_wrapper_record(job.wrapper_state_path or "")
    if (state is not None and state.verified and job.wrapper_id and job.boot_id
            and job.process_created_at and job.pid and job.pid > 1 and state.pgid and state.pgid > 1
            and (state.wrapper_id, state.pid, state.process_created_at, state.boot_id)
            == (job.wrapper_id, job.pid, job.process_created_at, job.boot_id)
            and (state.pgid == job.pgid or (job.pgid is None and job.lifecycle == JobLifecycle.STARTING.value))):
        return state
    return WrapperStatus(job.wrapper_id or "", False, False, record_present=present)


def _wrapper_gone(job: Job) -> bool:
    if not job.pid or job.pid <= 1 or not job.boot_id:
        return False
    current_boot = spawn.boot_id()
    if current_boot != job.boot_id:
        return not any(value.endswith("-boot") for value in (current_boot, job.boot_id))
    try:
        pidctl.probe(job.pid)
    except ProcessLookupError:
        return True
    except PermissionError:
        # The wrapper runs as this user, so another user's process holds the PID.
        return True
    except OSError:
        return False
    if job.wrapper_birth:
        from brindle.daemon import process_probe

        try:
            birth = process_probe.birth(job.pid)
        except OSError:
            return False
        return birth is not None and birth != job.wrapper_birth
    return False


def _wrapper_outcome(job: Job, status: WrapperStatus) -> str | None:
    if not status.verified:
        return None
    if status.group_killed:
        if job.kill_claim_id and job.kill_claim_id == status.claim_id:
            return JobLifecycle.KILLED.value
    elif not status.running and (status.exit_code is not None or status.term_signal is not None):
        return (JobLifecycle.SUCCEEDED.value if status.exit_code == 0 and not status.term_signal
                else JobLifecycle.FAILED.value)
    return None


def _unverifiable_survivor(job: Job, status: WrapperStatus) -> str | None:
    """Why a wrapper that is not proven gone still can't be resumed, or None.

    The one legitimate gap is release to publication: a STARTING row whose
    wrapper has its identity persisted but has not yet written its record. It
    ends when the wrapper publishes or exits, and nothing else waits on it.

    A committed kill claim also keeps the row open: its delivery may already
    be accepted by the live wrapper, whose record then names the claim, and
    settling first would clear the claim and drop that attribution. The
    wrapper's own record or its exit settles such a row."""
    if not job.pid or job.kill_claim_id is not None:
        return None     # not released yet (the launch or startup recovery settles it), or claimed
    if not status.verified:
        if job.lifecycle == JobLifecycle.STARTING.value and not status.record_present:
            return None
        return "wrapper_record_unverified"
    if not status.running:
        return None     # the record is final; the wrapper's exit settles it
    if not job.log_path or not status.log_inode or (job.log_inode is not None and job.log_inode != status.log_inode):
        return "log_identity_mismatch"
    try:
        log_inode = os.stat(job.log_path, follow_symlinks=False).st_ino
    except OSError:
        return "log_identity_mismatch"
    return None if log_inode == status.log_inode else "log_identity_mismatch"


def _delivery_identity(job: Job) -> tuple:
    return (job.owner_agent_id, job.workspace_id, job.wrapper_id, job.wrapper_state_path,
            job.pid, job.pgid, job.process_created_at, job.boot_id, job.wrapper_birth)


def reconcile_job_after_restart(
    db: DB,
    job: Job,
    *,
    now: float | None = None,
    startup: bool = False,
) -> Job:
    """Resume or finalize ``job`` from verified wrapper and log identity after daemon restart, or mark it ``lost``."""
    from brindle import jobs

    now = time.time() if now is None else now
    with db.tx() as conn:
        current = db.get_job(job.id)
        if current is None or not current.is_active:
            return current or job
        state = probe_wrapper_status(current)
        lifecycle = _wrapper_outcome(current, state)
        # Startup recovery runs before this daemon launches anything, so any
        # launch it overlaps belongs to an earlier daemon (see the release gate).
        with _IN_FLIGHT_LOCK:
            launching = not startup and current.id in _LAUNCHING
        lost_reason = None
        if lifecycle is None and not launching:
            if _wrapper_gone(current) or (
                    startup and current.lifecycle == JobLifecycle.STARTING.value and not current.pid):
                lost_reason = "wrapper_outcome_missing"
            else:
                lost_reason = _unverifiable_survivor(current, state)
            if lost_reason is not None:
                # The wrapper could publish between the first read and these
                # probes: settle only on what the fresh record still shows.
                state = probe_wrapper_status(current)
                lifecycle = _wrapper_outcome(current, state)
                if lifecycle is None and lost_reason != "wrapper_outcome_missing":
                    lost_reason = _unverifiable_survivor(current, state)
                if lifecycle is None and lost_reason is not None:
                    lifecycle = JobLifecycle.LOST.value
        if lifecycle is None:
            if (not launching and current.lifecycle == JobLifecycle.STARTING.value
                    and state.verified and state.running):
                # _unverifiable_survivor has matched the log to the record.
                return db.update_job(
                    current.id, lifecycle=JobLifecycle.RUNNING.value, pgid=state.pgid, log_inode=state.log_inode,
                )
            return current
        conn.execute(
            "UPDATE jobs SET lifecycle=?, exit_code=?, term_signal=?, finished_at=?, "
            "failure_reason=?, kill_claim_id=NULL WHERE id=?",
            (lifecycle, state.exit_code, state.term_signal, state.finished_at or now,
             lost_reason if lifecycle == JobLifecycle.LOST.value else state.reason, current.id),
        )
        jobs.resolve_job_incident(db, current.id, reason="terminal", now=now)
        jobs.resolve_job_wait(db, current.id, now=now)
        return db.get_job(current.id)


def reconcile_completed_wrappers(db: DB, *, now: float | None = None, startup: bool = False) -> list[Job]:
    from brindle.jobs import ACTIVE_LIFECYCLES

    return [reconcile_job_after_restart(db, job, now=now, startup=startup)
            for job in db.list_jobs(lifecycles=ACTIVE_LIFECYCLES)]


def _claim_kill_delivery(
    db: DB,
    conn,
    job: Job,
    *,
    requested_by: str,
    caller_agent_id: str | None,
    now: float,
) -> tuple[Job, WrapperStatus | None, str | None]:
    """Inside the write lock: recheck authority and identity, then pick the claim to deliver, if any."""
    from brindle import jobs

    current = db.get_job(job.id)
    if current is None:
        raise LookupError(job.id)
    if not jobs.authorize_job_kill(db, current, caller_kind=requested_by, caller_agent_id=caller_agent_id):
        raise PermissionError("Caller is not authorized to kill this job")
    open_claim = current.kill_claim_id
    with _IN_FLIGHT_LOCK:
        if current.is_terminal or (open_claim is not None and open_claim in _DELIVERING):
            return current, None, None
    if _delivery_identity(job) != _delivery_identity(current):
        raise RuntimeError("Job identity changed before kill could be claimed")
    state = probe_wrapper_status(current)
    if _wrapper_outcome(current, state) is not None:
        return current, state, None
    controllable = (
        current.lifecycle == JobLifecycle.RUNNING.value and state.verified
        and current.boot_id == spawn.boot_id() and state.running
        and bool(state.control_socket) and bool(state.control_key)
    )
    if open_claim is not None:
        # Its delivery failed, or died with an earlier daemon: deliver the
        # same claim again, never a replacement.
        return current, state, open_claim if controllable else None
    if not controllable:
        raise RuntimeError("Job has no verified wrapper control channel")
    claim_id = stdlib_secrets.token_hex(16)
    conn.execute(
        "UPDATE jobs SET kill_requested_at=?, kill_requested_by=?, kill_claim_id=? WHERE id=?",
        (now, caller_agent_id or requested_by, claim_id, current.id),
    )
    return current, state, claim_id


def terminate_job_group(
    db: DB,
    job: Job,
    *,
    requested_by: str,
    caller_agent_id: str | None = None,
    now: float | None = None,
) -> KillOutcome:
    """Perform one group-wide termination operation via the verified wrapper after rechecking live identity."""
    now = time.time() if now is None else now
    registered: list[str] = []
    try:
        with db.tx() as conn:
            current, state, claim_id = _claim_kill_delivery(
                db, conn, job, requested_by=requested_by, caller_agent_id=caller_agent_id, now=now,
            )
            if claim_id is not None:
                # Registered under the write lock, so a concurrent request in
                # this daemon sees the delivery before it could start another.
                with _IN_FLIGHT_LOCK:
                    _DELIVERING.add(claim_id)
                registered.append(claim_id)
    except BaseException:
        with _IN_FLIGHT_LOCK:
            _DELIVERING.difference_update(registered)
        raise
    if claim_id is not None:
        try:
            spawn.terminate_job_wrapper(
                control_socket=state.control_socket, control_key=state.control_key, claim_id=claim_id,
                pid=current.pid,
            )
        except OSError:
            # A transport failure cannot say whether the wrapper acted.
            pass
        finally:
            with _IN_FLIGHT_LOCK:
                _DELIVERING.discard(claim_id)
    result = reconcile_job_after_restart(db, current, now=now)
    return KillOutcome(
        result.id, result.lifecycle == JobLifecycle.KILLED.value, current.is_terminal,
        result.lifecycle, result.exit_code, result.term_signal, result.failure_reason,
    )
