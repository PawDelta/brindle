#!/usr/bin/env python3
"""desktop_release_gate.py: whether a pushed app-v* tag is an automated
release candidate, which app-release.yml's `release-gate` job may run without
a person's approval, or a tag that waits for one.

app-release.yml's `rc-automation` job runs this on every pushed app-v* tag,
before anything is built; `release-gate` then runs in the protected
`release-gate` environment (a reviewer must approve) unless this printed
auto=true, and every build and publish job needs `release-gate`.

auto=true only when all of these hold; nothing else bypasses the approval:

  - the push's sender (github.event.sender) is `<DESKTOP_RC_APP_SLUG>[bot]`,
    a Bot, GITHUB_ACTOR agrees, and that same bot triggered this run
    (GITHUB_TRIGGERING_ACTOR: a person re-running the bot's run is not the
    bot)
  - the tag was created by this push and not moved (created, not forced)
  - the tag is a canonical release candidate, app-v<X.Y.Z>-rc.<N> (no
    leading zeros, N >= 1), and app/package.json's version is exactly
    <X.Y.Z>-rc.<N>
  - the tagged commit is a full 40-hex SHA, the tag names it, and it is on
    origin/main

A tag pushed by anyone but the bot (DESKTOP_RC_APP_SLUG unset or not a
GitHub App slug included) is auto=false, as is a valid bot push re-run by a
person. Both wait for a reviewer. An invalid tag pushed by the bot fails
closed: this exits 1 and nothing is built or published.

Who pushed: GitHub sets the push event's sender from the credential that
authorized the push (an App installation token's is `<slug>[bot]`, type Bot;
GitHub reserves `[bot]` logins for Apps, and slugs are unique), and
GITHUB_ACTOR from the same sender, so the sender is authoritative and the
actor must agree with it. Neither changes on a re-run, which is why the
triggering actor is checked too. The tag object's tagger name and email are
never read: whoever pushes writes them, so they prove nothing.

Standard library only: the job runs it with the runner's python3.

Usage (the job's environment):
  python3 scripts/desktop_release_gate.py
    reads GITHUB_EVENT_NAME, GITHUB_REF_TYPE, GITHUB_REF_NAME, GITHUB_SHA,
    GITHUB_ACTOR, GITHUB_TRIGGERING_ACTOR, SENDER_LOGIN, SENDER_TYPE, TAG_CREATED,
    TAG_FORCED, DESKTOP_RC_APP_SLUG; writes auto=true|false to $GITHUB_OUTPUT
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# app-v<X.Y.Z>-rc.<N>: the version as package.json carries it, numbers without leading zeros.
NUMBER = r"(?:0|[1-9][0-9]*)"
CANONICAL_RC = re.compile(rf"^app-v({NUMBER}\.{NUMBER}\.{NUMBER}-rc\.[1-9][0-9]*)$")
# A GitHub App's slug: lowercase letters, digits and hyphens.
APP_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class Push:
    """What the tag's push event says, and what the checkout says about it."""
    event: str
    ref_type: str
    ref_name: str
    sha: str
    sender_login: str
    sender_type: str
    actor: str            # GITHUB_ACTOR: derived from the sender, so it must agree
    triggering_actor: str
    created: bool
    forced: bool
    app_slug: str
    package_version: str
    tag_sha: str          # the commit refs/tags/<ref_name> names in the checkout ('' if none)
    on_main: bool         # sha is an ancestor of (or is) origin/main


class GateError(Exception):
    """A bot-pushed tag that must not build: fail closed."""


def decide(push: Push) -> tuple[bool, str]:
    """(auto, why). Raises GateError when the bot pushed a tag that fails a check."""
    if push.event != "push" or push.ref_type != "tag":
        raise GateError(f"not a pushed tag ({push.event} of a {push.ref_type})")
    slug = push.app_slug.strip()
    if not slug:
        return False, "DESKTOP_RC_APP_SLUG is not set: a reviewer approves"
    if not APP_SLUG.match(slug):
        return False, f"DESKTOP_RC_APP_SLUG {slug!r} is not a GitHub App slug: a reviewer approves"
    bot = f"{slug}[bot]"
    if push.sender_login != bot:
        return False, f"pushed by {push.sender_login or 'nobody recorded'}, not {bot}: a reviewer approves"
    problems = []
    if push.sender_type != "Bot":
        problems.append(f"the sender is a {push.sender_type or 'nothing'}, not a Bot")
    if push.actor != bot:
        problems.append(f"GITHUB_ACTOR is {push.actor or 'unset'}, not the sender {bot}")
    if not push.created or push.forced:
        problems.append("the push did not create the tag (it existed, or was moved)")
    match = CANONICAL_RC.fullmatch(push.ref_name)
    if not match:
        problems.append(f"{push.ref_name} is not a release candidate tag app-v<X.Y.Z>-rc.<N>")
    elif match.group(1) != push.package_version:
        problems.append(f"{push.ref_name} does not match app/package.json version {push.package_version}")
    if not SHA.match(push.sha):
        problems.append(f"{push.sha!r} is not a commit SHA")
    elif push.tag_sha != push.sha:
        problems.append(f"{push.ref_name} names {push.tag_sha or 'no commit'}, not {push.sha}")
    elif not push.on_main:
        problems.append(f"{push.sha} is not on main")
    if problems:
        raise GateError(f"{bot} pushed {push.ref_name}, refused: " + "; ".join(problems))
    if push.triggering_actor != bot:
        return False, f"this run was started by {push.triggering_actor or 'nobody recorded'}: a reviewer approves"
    return True, f"{bot} pushed release candidate {push.ref_name} at {push.sha} on main: no approval needed"


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def from_environment(env: dict[str, str]) -> Push:
    sha = env.get("GITHUB_SHA", "")
    ref_name = env.get("GITHUB_REF_NAME", "")
    try:
        package_version = json.loads((ROOT / "app" / "package.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError, TypeError):
        package_version = ""
    tag = _git("rev-parse", "--verify", "--quiet", f"refs/tags/{ref_name}^{{commit}}") if ref_name else None
    tag_sha = tag.stdout.strip() if tag is not None and tag.returncode == 0 else ""
    on_main = bool(SHA.match(sha)) and _git("merge-base", "--is-ancestor", sha, "origin/main").returncode == 0
    return Push(
        event=env.get("GITHUB_EVENT_NAME", ""), ref_type=env.get("GITHUB_REF_TYPE", ""), ref_name=ref_name,
        sha=sha, sender_login=env.get("SENDER_LOGIN", ""), sender_type=env.get("SENDER_TYPE", ""),
        actor=env.get("GITHUB_ACTOR", ""), triggering_actor=env.get("GITHUB_TRIGGERING_ACTOR", ""),
        created=env.get("TAG_CREATED", "") == "true", forced=env.get("TAG_FORCED", "") != "false",
        app_slug=env.get("DESKTOP_RC_APP_SLUG", ""), package_version=package_version,
        tag_sha=tag_sha, on_main=on_main)


def main(env: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    try:
        auto, why = decide(from_environment(env))
    except GateError as e:
        print(f"::error::{e}")
        return 1
    print(why)
    for name, line in (("GITHUB_OUTPUT", f"auto={'true' if auto else 'false'}"), ("GITHUB_STEP_SUMMARY", f"Release gate: {why}")):
        if env.get(name):
            with open(env[name], "a", encoding="utf-8") as out:
                out.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
