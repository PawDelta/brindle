"""What GitHub says about a pushed commit, read with the GitHub CLI: the checks
autopilot confirms after a push (:func:`brindle.autopilot._verify_push`).
Anything that can't be read is None, never a pass or a failure."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Mapping

from brindle import git, spawn

GH_LIMIT = 120.0   # seconds one gh call may take


def remote_gh_env(cwd: str, remote: str) -> dict[str, str] | None:
    """Resolve gh's host and repository from the same remote git probes."""
    try:
        proc = git.run(["remote", "get-url", "--", remote], cwd, check=False)
    except git.GitError:
        return None
    url = (proc.stdout or "").strip()
    match = re.fullmatch(r"(?:(?:https?|ssh|git)://(?:[^/@]+@)?([\w.-]+)(?::(\d+))?/|"
                         r"(?:[\w.-]+@)?([\w.-]+):)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url)
    if proc.returncode != 0 or not match:
        return None
    host, port, scp_host, repo = match.groups()
    host = host or scp_host
    if port and url.startswith(("http://", "https://")):
        host = f"{host}:{port}"
    return {"GH_HOST": host, "GH_REPO": f"{host}/{repo}"}


def _gh(args: list[str], cwd: str, env: Mapping[str, str]) -> str | None:
    """What ``gh`` printed, or None when it isn't installed, failed or didn't finish."""
    try:
        proc = spawn.read(["gh", *args], cwd=cwd, env={**os.environ, **env, "GH_PROMPT_DISABLED": "1"},
                          timeout=GH_LIMIT)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        return None
    return proc.stdout if proc.returncode == 0 else None


def pr_head_sha(cwd: str, number: str, env: Mapping[str, str]) -> str | None:
    """Read the head used by gh pr checks in this checkout."""
    out = _gh(["pr", "view", number, "--repo", env["GH_REPO"], "--json", "headRefOid", "--jq", ".headRefOid"],
              cwd, env)
    return None if out is None else out.strip()


def commit_ci_state(cwd: str, sha: str, env: Mapping[str, str]) -> str | None:
    """Combine check runs and legacy commit statuses for the pushed commit."""
    repo = env["GH_REPO"].split("/", 1)[1]
    commit = f"repos/{repo}/commits/{sha}"
    every_page = ["--paginate", "--slurp", "--hostname", env["GH_HOST"]]
    runs = _gh(["api", f"{commit}/check-runs", *every_page], cwd, env)
    combined = _gh(["api", f"{commit}/status", *every_page], cwd, env) if runs is not None else None
    if runs is None or combined is None:
        return None
    try:
        statuses = json.loads(combined)
        checks = [check for page in json.loads(runs) for check in page["check_runs"]]
        status = statuses[0]
        # GitHub reports a pending combined state even when there are no legacy statuses.
        has_status = status["total_count"] > 0
        if (any(check["status"] != "completed" for check in checks)
                or (has_status and status["state"] == "pending")
                or any(item["state"] == "pending" for page in statuses for item in page["statuses"])):
            return "pending"
        if status["state"] in ("failure", "error") or any(
            check["conclusion"] in ("failure", "cancelled", "timed_out", "action_required")
            for check in checks
        ):
            return "failure"
        if (checks or has_status) and (not has_status or status["state"] == "success") and all(
            check["status"] == "completed" and check["conclusion"] in ("success", "neutral", "skipped")
            for check in checks
        ):
            return "success"
        return "pending"
    except (ValueError, KeyError, IndexError, TypeError):
        return None
