"""Launch the configured reviewer on one pinned PR range, read-only.

:func:`run` is what :func:`brindle.pr_review.run_reviewer` does. The reviewer
is the repository's configured review profile (``review_profile``, else
``reviewer``), started headless with the packaged ``pr_review.md`` and the
pinned base and head:

* It works in a detached worktree made at the head commit for this review,
  never in the person's checkout, whose branch or edits may be elsewhere.
  The worktree is removed afterwards.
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
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git

if TYPE_CHECKING:
    from brindle.pr_review import Target, Verdict
    from brindle.profiles import Profile

INCOMPLETE = "Review incomplete"
BLOCK = "brindle-review"
PRIORITIES = ("P0", "P1", "P2", "P3")
READ_TOOLS = "Read,Grep,Glob"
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


def reviewer_profile(repo_root: str) -> "Profile":
    """The repository's configured reviewer, as request_review would pick it
    without a worker to pair it with."""
    from brindle.agents import default_review_profile
    from brindle.config import load_repo_config
    from brindle.profiles import load_profile

    cfg = load_repo_config(repo_root)
    name = default_review_profile(cfg, None, None, repo_root)
    if not name:
        raise Incomplete("no reviewer profile is configured (set review_profile)")
    try:
        return load_profile(name, repo_root)
    except Exception as e:  # noqa: BLE001 -- any broken profile means no review
        raise Incomplete(f"reviewer profile {name!r} can't be loaded: {e}") from e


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
    profile = reviewer_profile(repo)
    if profile.provider not in ("codex", "claude"):
        raise Incomplete(f"reviewer profile {profile.name!r} uses the {profile.provider} provider, "
                         "which can't run a read-only PR review; set review_profile to a "
                         "Codex or Claude reviewer")
    scratch = tempfile.mkdtemp(prefix="brindle-pr-review-")
    tree = str(Path(scratch) / "tree")
    try:
        try:
            git.run(["worktree", "add", "--detach", tree, target.head_sha], repo)
        except git.GitError as e:
            raise Incomplete(f"couldn't check out the head commit for review: {e}") from e
        diff_path = Path(scratch) / "pr.diff"
        diff = git.run(["diff", "--no-color", "--no-ext-diff", f"{target.base_sha}...{target.head_sha}"],
                       repo).stdout
        diff_path.write_text(diff, encoding="utf-8")
        prompt = build_prompt(target, merge_base, tree, str(diff_path))
        text = _launch(profile, prompt, tree, scratch)
        _check_untouched(tree, target.head_sha)
        return parse(text, target)
    finally:
        _remove(repo, tree, scratch)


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


def _environment(profile: "Profile") -> dict[str, str]:
    from brindle.provider_homes import launch_env

    env = {**os.environ, **profile.env, **launch_env(profile.provider)}
    for name in list(env):
        if name.startswith("BRINDLE_AGENT") or name in _DROPPED_ENV:
            del env[name]
    return env


def command(profile: "Profile", tree: str, scratch: str, last: str) -> list[str]:
    """The reviewer's argv: headless, read-only, with no MCP servers."""
    from brindle import providers

    if profile.provider == "codex":
        argv = [providers.codex_binary(), "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                "-C", tree, "-c", "mcp_servers={}", "--output-last-message", last]
        if profile.model:
            argv += ["--model", profile.model]
        if profile.effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(profile.effort)}"]
        return [*argv, "-"]
    # --add-dir is variadic: keep a flag after it (the prompt comes on stdin).
    argv = [providers.claude_binary(), "-p", "--add-dir", scratch, "--output-format", "json",
            "--tools", READ_TOOLS, "--allowedTools", READ_TOOLS, "--permission-mode", "dontAsk",
            "--strict-mcp-config", "--no-session-persistence"]
    if profile.model:
        argv += ["--model", profile.model]
    if profile.effort:
        argv += ["--effort", profile.effort]
    return argv


def _launch(profile: "Profile", prompt: str, tree: str, scratch: str) -> str:
    from brindle import spawn
    from brindle.ci_adapters import REVIEW_TIMEOUT, claude_env

    last = str(Path(scratch) / "reply.txt")
    argv = command(profile, tree, scratch, last)
    env = _environment(profile)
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
    if Path(tree).exists():
        git.run(["worktree", "remove", "--force", tree], repo, check=False)
    shutil.rmtree(scratch, ignore_errors=True)
    git.run(["worktree", "prune"], repo, check=False)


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
