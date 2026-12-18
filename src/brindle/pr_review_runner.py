"""Launch the configured reviewer on one pinned PR range, read-only.

:func:`run` is what :func:`brindle.pr_review.run_reviewer` does. The reviewer
is the repository's configured review profile (``review_profile``, else
``reviewer``), started headless with the packaged ``pr_review.md`` and the
pinned base and head:

* Before anything is checked out it passes request_review's gate
  (``agents._reviewer_can_run``: air-gap mode, the provider installed and
  signed in, its health, model policy) with the model that gate resolved,
  and its profile's auth route is checked.
* It works in a detached worktree made at the head commit for this review,
  never in the person's checkout, whose branch or edits may be elsewhere.
  No git hook runs while it is made, and the PR's ``.claude``, ``.codex``,
  ``.agents`` and ``.mcp.json`` are left out of it, so the PR can't give the
  reviewer settings, hooks, MCP servers or skills (Claude Code also loads
  user settings only). The worktree is removed afterwards.
* It runs read-only: Codex in its read-only sandbox, Claude Code with only
  its Read, Grep and Glob tools. Neither gets an MCP server (so no brindle
  tools and no subagents through them), brindle's agent identity or a
  GitHub token, so it can't start workers or write to the PR.
* Its reply must end with one ``brindle-review`` block that names the pinned
  base and head and says whether the review is complete. Anything else (no
  block, broken JSON, other revisions, an incomplete review, a failed or
  stopped run, a changed worktree) raises :class:`Incomplete`, a
  ``RuntimeError`` whose message starts with :data:`INCOMPLETE` and has any
  secret masked: the run fails closed and never yields a verdict.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git, private_file

if TYPE_CHECKING:
    from brindle.pr_review import Target, Verdict
    from brindle.profiles import Profile

INCOMPLETE = "Review incomplete"
BLOCK = "brindle-review"
PRIORITIES = ("P0", "P1", "P2", "P3")
READ_TOOLS = "Read,Grep,Glob"
# The project files through which Claude Code or Codex would take settings,
# hooks, MCP servers, skills or agents from the checkout they run in.
PROJECT_CONFIG = (".claude", ".codex", ".agents", ".mcp.json")
SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
FENCE = re.compile(r"^```" + BLOCK + r"[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
# What the reviewer's environment never carries: brindle's identity (so it
# can't act as the caller through brindle) and GitHub credentials (so it
# can't comment on, approve or push to the PR).
_DROPPED_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


MAX_REASON = 600


class Incomplete(RuntimeError):
    """The review can't count. Raised inside with the bare reason; :func:`run`
    raises it again with :data:`INCOMPLETE`, the range, and secrets masked."""


@dataclass(frozen=True)
class Finding:
    priority: str
    title: str
    location: str
    detail: str


@dataclass(frozen=True)
class Reply:
    approved: bool
    findings: tuple[Finding, ...]
    summary: str


def rubric() -> str:
    """The packaged whole-PR review instructions."""
    return resources.files("brindle").joinpath("pr_review.md").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Reviewer:
    profile: "Profile"
    model: str | None          # the model the gate cleared, passed to the CLI
    env: dict[str, str]        # the CLI's environment (see _environment)


def reviewer(repo_root: str) -> Reviewer:
    """The repository's configured reviewer, as request_review would pick it
    without a worker to pair it with, cleared by the gate request_review uses
    (air-gap mode, the provider installed and signed in, its health, model
    policy) with the model that gate resolved."""
    import time

    from brindle import agents
    from brindle.config import load_repo_config
    from brindle.db import Workspace
    from brindle.profiles import compose, subscription_token_problem

    try:
        cfg = load_repo_config(repo_root)
    except ValueError as e:
        raise Incomplete(f"can't read this repo's brindle config: {e}") from e
    name = agents.default_review_profile(cfg, None, None, repo_root)
    if not name:
        raise Incomplete("no reviewer profile is configured (set review_profile)")
    branch = git.run(["symbolic-ref", "--short", "-q", "HEAD"], repo_root, check=False).stdout.strip()
    # The checkout under review as the workspace the gate decides for: the
    # same repo config, path and branch a pane there would be judged by.
    ws = Workspace("pr-review", repo_root, "pr-review", "session", branch or "HEAD", None,
                   repo_root, None, "", time.time())
    try:
        profile = compose("reviewer", name, repo_root)
        if why := subscription_token_problem(profile):
            raise Incomplete(why)
        if profile.provider not in ("codex", "claude"):
            raise Incomplete(f"reviewer profile {name!r} uses the {profile.provider} provider, "
                             "which can't run a read-only PR review; set review_profile to a "
                             "Codex or Claude reviewer")
        launch = agents.resolve_review_launch(profile, ws, None)
        agents._reviewer_can_run(name, ws, cfg, launch=launch)
        env = _environment(profile, launch.config_home if launch else None)
    except Incomplete:
        raise
    except Exception as e:  # noqa: BLE001 -- anything the gate can't clear means no review
        raise Incomplete(f"reviewer profile {name!r} can't run: {e}") from e
    return Reviewer(profile, launch.model if launch else profile.model, env)


def run(target: "Target") -> "Verdict":
    """Review ``target``'s merge-base-to-head diff with the configured reviewer.
    Raises :class:`Incomplete` when there is no complete, valid review."""
    from brindle.pr_review import Verdict
    from brindle.redact import mask

    span = f"{str(target.base_sha)[:12]}..{str(target.head_sha)[:12]}"
    try:
        reply = _review(target)
    except Incomplete as e:
        reason = mask(str(e))
        if len(reason) > MAX_REASON:
            reason = reason[:MAX_REASON] + "..."
        raise Incomplete(f"{INCOMPLETE} for {span}: {reason}") from None
    return Verdict(reply.approved, render(reply, span))


def render(reply: Reply, span: str) -> str:
    if reply.approved:
        head = f"Approved {span}: no findings."
    else:
        head = f"Changes requested for {span}:"
    lines = [head]
    for f in reply.findings:
        lines.append(f"- [{f.priority}] {f.title} ({f.location})")
        if f.detail:
            lines.extend(f"  {line}" for line in f.detail.splitlines())
    if reply.summary:
        lines += ["", reply.summary]
    return "\n".join(lines)


def _review(target: "Target") -> Reply:
    repo = target.repo_root
    _check_commits(target)
    try:
        merge_base = git.out(["merge-base", target.base_sha, target.head_sha], repo)
    except git.GitError as e:
        raise Incomplete(f"no merge base between the pinned commits: {e}") from e
    if merge_base == target.head_sha:
        raise Incomplete("the head adds nothing to the base, so there is no change to review")
    chosen = reviewer(repo)    # cleared before anything is checked out
    scratch = private_file.make_temp_dir(prefix="brindle-pr-review-")
    tree = str(Path(scratch) / "tree")
    try:
        _checkout(repo, tree, target.head_sha, scratch)
        diff_path = Path(scratch) / "pr.diff"
        diff = git.run(["diff", "--no-color", "--no-ext-diff", f"{target.base_sha}...{target.head_sha}"],
                       repo).stdout
        diff_path.write_text(diff, encoding="utf-8")
        prompt = build_prompt(target, merge_base, tree, str(diff_path))
        text = _launch(chosen, prompt, tree, scratch)
        _check_untouched(tree, target.head_sha)
        return parse(text, target)
    finally:
        _remove(repo, tree, scratch)


def _checkout(repo: str, tree: str, head: str, scratch: str) -> None:
    """A detached worktree of ``head`` at ``tree`` that can't configure the
    reviewer: no git hook runs while it is made (a hooksPath inside the repo
    would run the PR's own script), and the agent CLIs' project files
    (PROJECT_CONFIG) are left out of it, so neither CLI loads the PR's
    settings, hooks, MCP servers or skills. They stay readable through git
    (``git show HEAD:<path>``) and in the diff."""
    hooks = Path(scratch) / "no-hooks"
    hooks.mkdir()
    try:
        git.run(["-c", f"core.hooksPath={hooks}", "worktree", "add", "--detach", tree, head], repo)
        found = git.run(["ls-files", "-z", "--", *PROJECT_CONFIG], tree).stdout.split("\0")
        paths = [p for p in found if p]
        if paths:
            # Tracked but absent from disk, without the checkout counting as changed.
            git.run(["update-index", "--skip-worktree", "--", *paths], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't check out the head commit for review: {e}") from e
    for name in PROJECT_CONFIG:
        target = Path(tree) / name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()


def _check_commits(target: "Target") -> None:
    for which, sha in (("base", target.base_sha), ("head", target.head_sha)):
        if not SHA.fullmatch(sha or ""):
            raise Incomplete(f"the {which} revision {sha!r} isn't a full commit ID")
        if not git.ok(["cat-file", "-e", f"{sha}^{{commit}}"], target.repo_root):
            raise Incomplete(f"the {which} commit {sha} isn't in {target.repo_root}")


def build_prompt(target: "Target", merge_base: str, tree: str, diff_path: str) -> str:
    return f"""{rubric().rstrip()}

## The pinned change

Review exactly these revisions of the repository:

- Base commit: {target.base_sha}
- Head commit: {target.head_sha}
- Merge base: {merge_base}

Your working directory, {tree}, is a detached checkout of the head commit
made for this review. Read code there and nowhere else: other checkouts of
this repository may be on other commits. The full diff from the merge base to
the head (`git diff {target.base_sha}...{target.head_sha}`) is in {diff_path}.

## Reply format

End your reply with exactly one fenced block tagged `{BLOCK}` holding one
JSON object, and nothing after it:

```{BLOCK}
{{"base": "<base commit>", "head": "<head commit>", "complete": true,
 "approved": false,
 "findings": [{{"priority": "P1", "title": "...", "location": "path:line",
               "detail": "trigger, impact and suggested fix"}}],
 "summary": "one or two sentences"}}
```

`base` and `head` are the full commit IDs you reviewed. Set `complete` to
false if you couldn't verify the revisions or inspect the whole diff, and say
why in `summary`. Set `approved` to true only for a complete review with no
findings. `priority` is one of {", ".join(PRIORITIES)}.
"""


def _environment(profile: "Profile", config_home: str | None) -> dict[str, str]:
    """The reviewer's environment: the profile's own variables and auth route
    (a ProfileError when its auth can't be met) and the CLI home the gate
    cleared it with, less brindle's agent identity and GitHub credentials."""
    from brindle import provider_homes
    from brindle.cloud_login import profile_env

    home = (provider_homes.env_for(profile.provider, config_home) if config_home is not None
            else provider_homes.launch_env(profile.provider))
    env = {**os.environ, **profile.env, **profile_env(profile, profile.env), **home}
    for name in list(env):
        if name.startswith("BRINDLE_AGENT") or name in _DROPPED_ENV:
            del env[name]
    return env


def command(chosen: Reviewer, tree: str, scratch: str, last: str) -> list[str]:
    """The reviewer's argv: headless, read-only, with no MCP servers and only
    the person's own (user) settings."""
    from brindle import providers

    profile = chosen.profile
    if profile.provider == "codex":
        argv = [providers.codex_binary(), "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                "-C", tree, "-c", "mcp_servers={}", "--output-last-message", last]
        if chosen.model:
            argv += ["--model", chosen.model]
        if profile.effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(profile.effort)}"]
        return [*argv, "-"]
    # --add-dir is variadic: keep a flag after it (the prompt comes on stdin).
    argv = [providers.claude_binary(), "-p", "--add-dir", scratch, "--output-format", "json",
            "--tools", READ_TOOLS, "--allowedTools", READ_TOOLS, "--permission-mode", "dontAsk",
            "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence"]
    if chosen.model:
        argv += ["--model", chosen.model]
    if profile.effort:
        argv += ["--effort", profile.effort]
    return argv


def _launch(chosen: Reviewer, prompt: str, tree: str, scratch: str) -> str:
    from brindle import spawn
    from brindle.ci_adapters import REVIEW_TIMEOUT, claude_env

    profile = chosen.profile
    last = str(Path(scratch) / "reply.txt")
    argv = command(chosen, tree, scratch, last)
    env = chosen.env
    if profile.provider == "claude":
        env = claude_env(env)
    try:
        proc = spawn.read(argv, cwd=tree, env=env, input=prompt, timeout=REVIEW_TIMEOUT,
                          reap=True, to_its_end=True)
    except subprocess.TimeoutExpired as e:
        raise Incomplete(f"the reviewer ({profile.name}) didn't finish in time") from e
    except (OSError, spawn.Busy) as e:
        raise Incomplete(f"couldn't start the reviewer ({profile.name}): {e}") from e
    if proc.returncode != 0:
        raise Incomplete(f"the reviewer ({profile.name}) exited with status {proc.returncode}")
    if profile.provider == "codex":
        try:
            return Path(last).read_text(encoding="utf-8")
        except OSError as e:
            raise Incomplete(f"the reviewer ({profile.name}) left no reply") from e
    try:
        data = json.loads(proc.stdout)
    except ValueError as e:
        raise Incomplete(f"the reviewer ({profile.name}) printed something other than its result") from e
    if not isinstance(data, dict) or data.get("is_error") or not isinstance(data.get("result"), str):
        raise Incomplete(f"the reviewer ({profile.name}) ended on an error")
    return data["result"]


def _check_untouched(tree: str, head: str) -> None:
    """The review checkout is still the head commit, unchanged."""
    try:
        now = git.out(["rev-parse", "HEAD"], tree)
        dirty = git.out(["status", "--porcelain", "--untracked-files=all"], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't confirm the review checkout afterwards: {e}") from e
    if now != head:
        raise Incomplete(f"the review checkout moved to {now} during the review")
    if dirty:
        raise Incomplete("the review checkout was changed during the review")


def _remove(repo: str, tree: str, scratch: str) -> None:
    """Remove this review's worktree and nothing else: no prune, which would
    also drop other worktrees whose folders are missing for now."""
    admin = _admin_dir(tree)
    if Path(tree).exists():
        git.run(["worktree", "remove", "--force", tree], repo, check=False)
    shutil.rmtree(scratch, ignore_errors=True)
    if admin is not None and admin.is_dir():
        # git couldn't remove it: its record under .git/worktrees is ours alone.
        shutil.rmtree(admin, ignore_errors=True)


def _admin_dir(tree: str) -> Path | None:
    """The record git keeps for the worktree at ``tree`` (``.git/worktrees/<name>``),
    from the ``gitdir:`` line of its ``.git`` file."""
    try:
        line = (Path(tree) / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    admin = Path(line.removeprefix("gitdir:").strip())
    if not admin.is_absolute():     # worktree.useRelativePaths
        admin = (Path(tree) / admin).resolve()
    return admin if admin.parent.name == "worktrees" else None


def parse(text: str, target: "Target") -> Reply:
    """The reviewer's final block, checked against the pinned revisions.
    Raises :class:`Incomplete` for anything short of a complete, valid review."""
    blocks = FENCE.findall(text or "")
    if len(blocks) != 1:
        raise Incomplete(f"the reviewer's reply has {len(blocks)} {BLOCK} blocks, not one")
    if text[text.rfind("```") + 3:].strip():
        raise Incomplete(f"the reviewer's reply goes on after its {BLOCK} block")
    try:
        data = json.loads(blocks[0])
    except ValueError as e:
        raise Incomplete(f"the reviewer's {BLOCK} block isn't valid JSON") from e
    if not isinstance(data, dict):
        raise Incomplete(f"the reviewer's {BLOCK} block isn't a JSON object")
    if (data.get("base"), data.get("head")) != (target.base_sha, target.head_sha):
        raise Incomplete(f"the reviewer reported on {data.get('base')!r}..{data.get('head')!r}, "
                         "not the pinned revisions")
    summary = data.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    if data.get("complete") is not True:
        raise Incomplete("the reviewer marked its review incomplete" + (f": {summary}" if summary else ""))
    approved = data.get("approved")
    raw = data.get("findings")
    if not isinstance(approved, bool) or not isinstance(raw, list):
        raise Incomplete(f"the reviewer's {BLOCK} block lacks a true/false approved or a findings list")
    findings = tuple(_finding(item) for item in raw)
    if approved and findings:
        raise Incomplete("the reviewer approved while reporting findings")
    if not approved and not findings:
        raise Incomplete("the reviewer withheld approval without a finding")
    return Reply(approved, findings, summary)


def _finding(item) -> Finding:
    if not isinstance(item, dict):
        raise Incomplete("a finding isn't a JSON object")
    fields = {k: item.get(k) for k in ("priority", "title", "location", "detail")}
    if fields["priority"] not in PRIORITIES:
        raise Incomplete(f"a finding has priority {fields['priority']!r}, not one of {', '.join(PRIORITIES)}")
    for k in ("title", "location"):
        if not isinstance(fields[k], str) or not fields[k].strip():
            raise Incomplete(f"a finding has no {k}")
    detail = fields["detail"] if isinstance(fields["detail"], str) else ""
    return Finding(fields["priority"], fields["title"].strip(), fields["location"].strip(), detail.strip())
