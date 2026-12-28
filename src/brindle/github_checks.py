"""What GitHub says about a pushed commit, read with the GitHub CLI or brindle's
own sign-in (brindle.github_prs): the checks autopilot confirms after a push (:func:`brindle.autopilot._verify_push`).
Anything that can't be read is None, never a pass or a failure."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Mapping

from brindle import git, github_prs, spawn

GH_LIMIT = 120.0   # seconds one gh call may take
PR_CHECKS_COMMAND = re.compile(r"\s*gh\s+pr\s+checks(?![\w-])")
# The forms of `gh pr checks` brindle answers itself: an optional PR number among the flags that only
# change how gh waits or lists, and --required.
_PR_CHECKS = re.compile(
    r"\s*gh\s+pr\s+checks((?:\s+(?:\d+|--watch|--fail-fast|--required|(?:--interval|-i)[ =]\d+))*)\s*")


def remote_gh_env(cwd: str, remote: str) -> dict[str, str] | None:
    """Resolve gh's host and repository from the same remote git probes."""
    try:
        proc = git.run(["remote", "get-url", "--", remote], cwd, check=False)
    except git.GitError:
        return None
    return repo_gh_env(cwd, (proc.stdout or "").strip()) if proc.returncode == 0 else None


def repo_gh_env(cwd: str, url: str) -> dict[str, str] | None:
    """The gh environment targeting a Git remote URL."""
    if (slug := github_prs.github_slug(url)) and github_prs.serves(cwd, url):
        return {"GH_HOST": "github.com", "GH_REPO": f"github.com/{slug}"}
    match = re.fullmatch(r"(?:(?:https?|ssh|git)://(?:[^/@]+@)?([\w.-]+)(?::(\d+))?/|"
                         r"(?:[\w.-]+@)?([\w.-]+):)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url)
    if not match:
        return None
    host, port, scp_host, repo = match.groups()
    host = host or scp_host
    if port and url.startswith(("http://", "https://")):
        host = f"{host}:{port}"
    return {"GH_HOST": host, "GH_REPO": f"{host}/{repo}"}


def _gh(args: list[str], cwd: str, env: Mapping[str, str]) -> str | None:
    """What ``gh`` printed, or None when it isn't installed, failed or didn't finish."""
    try:
        proc = github_prs.read(["gh", *args], cwd=cwd, env={**os.environ, **env, "GH_PROMPT_DISABLED": "1"},
                               timeout=GH_LIMIT)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        return None
    return proc.stdout if proc.returncode == 0 else None


def pr_head_sha(cwd: str, number: str, env: Mapping[str, str]) -> str | None:
    """Read the head used by gh pr checks in this checkout."""
    out = _gh(["pr", "view", number, "--repo", env["GH_REPO"], "--json", "headRefOid", "--jq", ".headRefOid"],
              cwd, env)
    return None if out is None else out.strip()


def brindle_check(cwd: str, cmd: str, target: str, sha: str,
                  env: Mapping[str, str]) -> tuple[bool, str, bool] | None:
    """A ``gh pr checks`` milestone check where gh can't act for the person
    (github_prs.serves): GitHub's verdict on ``sha``, as run_check's (passed, output,
    completed). None for any other command, or where gh runs it. A form brindle can't
    answer is never run by gh there, as that could be another account: no verdict."""
    if not PR_CHECKS_COMMAND.match(cmd) or not github_prs.serves(cwd, env.get("GH_REPO")):
        return None
    if not target.isdecimal():
        return False, f"$ {cmd}\nbrindle can't verify PR checks for a branch target. Use a PR number for after_push.", False
    found = _PR_CHECKS.fullmatch(cmd)
    if not found or any(n != target for n in re.findall(r"(?<![\w=-])(?<!-i )(?<!--interval )\d+", found[1])):
        return False, f"$ {cmd}\nbrindle's GitHub sign-in can't run this form: use `gh pr checks {target}`", False
    state = commit_ci_state(cwd, sha, env)
    if state == "failure" and "--required" in found[1]:
        state = None        # which checks are required can't be read: the failure may be of another
    said = {"success": "passed", "failure": "failed"}.get(state, "still running, or not all readable (a pasted token needs Commit statuses: read)")
    return state == "success", f"$ {cmd}\nCI on {sha}: {said}", state in ("success", "failure")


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
        pages = json.loads(runs)
        checks = [check for page in pages for check in page["check_runs"]]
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
        if status.get("unreadable") or any(page.get("unreadable") for page in pages):
            return None     # something brindle's sign-in may not read: what it can read proves no pass
        if (checks or has_status) and (not has_status or status["state"] == "success") and all(
            check["status"] == "completed" and check["conclusion"] in ("success", "neutral", "skipped")
            for check in checks
        ):
            return "success"
        return "pending"
    except (ValueError, KeyError, IndexError, TypeError):
        return None
