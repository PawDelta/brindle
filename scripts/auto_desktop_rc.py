"""Gate and push desktop RC tags from successful main push workflows."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from urllib.parse import urlencode

from desktop_release_gate import CANONICAL_RC

REQUIRED_WORKFLOWS = ("ci.yml", "app.yml")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def candidate_tag(sha: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected a full commit SHA")
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", sha, "origin/main"])
    if ancestor.returncode == 1:
        return None
    ancestor.check_returncode()
    version = json.loads(git("show", f"{sha}:app/package.json"))["version"]
    tag = f"app-v{version}"
    if not CANONICAL_RC.fullmatch(tag):
        return None
    parents = git("show", "-s", "--format=%P", sha).split()
    if not parents:
        return None
    previous = json.loads(git("show", f"{parents[0]}:app/package.json"))["version"]
    return tag if version != previous else None


def workflow_runs(repo: str, workflow: str, sha: str):
    query = urlencode({"branch": "main", "event": "push", "head_sha": sha, "per_page": 100})
    pages = json.loads(subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/actions/workflows/{workflow}/runs?{query}"],
        text=True, env={**os.environ, "GH_TOKEN": os.environ.get("ACTIONS_READ_TOKEN") or os.environ["GH_TOKEN"]},
    ))
    return (run for page in pages for run in page["workflow_runs"])


def ready_tag(repo: str, sha: str) -> str | None:
    tag = candidate_tag(sha)
    if tag is None:
        return None
    for workflow in REQUIRED_WORKFLOWS:
        runs = (
            run for run in workflow_runs(repo, workflow, sha)
            if run["head_sha"] == sha and run["head_branch"] == "main"
            and run["event"] == "push" and run["head_repository"]["full_name"] == repo
        )
        latest = max(runs, key=lambda run: (run["created_at"], run["id"]), default=None)
        if latest is None or latest["status"] != "completed" or latest["conclusion"] != "success":
            print(f"Waiting for a successful {workflow} push run on main at {sha}")
            return None
    return tag


def remote_tag_matches(ref: str, sha: str) -> bool:
    peeled = f"{ref}^{{}}"
    refs = {name: oid for oid, name in (
        line.split() for line in git("ls-remote", "origin", ref, peeled).splitlines()
    )}
    if ref not in refs:
        return False
    if refs.get(peeled) != sha:
        raise RuntimeError(f"{ref} already exists and is not an annotated tag for {sha}")
    return True


def push_tag(tag: str, sha: str, slug: str) -> None:
    git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    if candidate_tag(sha) != tag:
        raise RuntimeError(f"{sha} is no longer an eligible version-change commit on main")
    ref = f"refs/tags/{tag}"
    if remote_tag_matches(ref, sha):
        return
    if ready_tag(os.environ["GITHUB_REPOSITORY"], sha) != tag:
        return
    bot = f"{slug}[bot]"
    git("-c", f"user.name={bot}", "-c", f"user.email={bot}@users.noreply.github.com",
        "tag", "--annotate", "--message", f"Desktop release candidate {tag}", tag, sha)
    try:
        git("push", "origin", f"{ref}:{ref}")
    except subprocess.CalledProcessError:
        # Another run may have created this exact tag after our lookup.
        if not remote_tag_matches(ref, sha):
            raise


if __name__ == "__main__":
    sha = os.environ["HEAD_SHA"]
    if sys.argv[1:] == ["check"]:
        tag = ready_tag(os.environ["GITHUB_REPOSITORY"], sha)
        if tag:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"tag={tag}", file=output)
    elif sys.argv[1:] == ["tag"]:
        push_tag(os.environ["RC_TAG"], sha, os.environ["APP_SLUG"])
    else:
        sys.exit("Usage: auto_desktop_rc.py {check,tag}")
