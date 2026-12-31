"""The ``gh`` commands brindle runs for itself: pull requests and a pushed commit's CI.

:func:`read` and :func:`action` take the ``gh`` command line. ``gh`` runs it, as it
always did, unless the person connected GitHub to brindle (brindle.github_connect),
the repository is on github.com and ``gh`` isn't signed in as that same account (or
isn't there). Then brindle answers the command itself, from GitHub's REST API with
its own sign-in, in ``gh``'s words: never another account than the connected one.

An installation of brindle's app may not have accepted its "Commit statuses"
permission yet, so a token may not be able to read them. A commit whose statuses
can't be read is never said to have passed (``statusesUnknown`` here,
``unreadable`` to github_checks)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Mapping

from brindle import git, github_connect, spawn

_GITHUB_ORIGIN = re.compile(r"(?:(?:https?|ssh|git)://(?:[^@/]+@)?(?:ssh\.)?github\.com(?::\d+)?/|(?:[^@/]+@)?github\.com:)"
                            r"([^/]+/[^/]+?)(?:\.git)?/?", re.IGNORECASE)
_PR_URL = re.compile(r"https?://([^/]+)/([^/]+/[^/]+)/pull/(\d+)/?")
_COMMIT_API = re.compile(r"repos/([\w.-]+/[\w.-]+)/commits/([0-9A-Za-z]+)/(check-runs|status)")
_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN")
MERGE_UNAVAILABLE = "brindle can't merge this PR through REST. Check the merge requirements and merge queue on GitHub."
_VALUED = {"--json", "-q", "--jq", "--repo", "--hostname", "--base", "--head", "--title", "--body",
           "--match-head-commit", "--state", "--search", "--limit"}


class _Failed(Exception):
    """The command didn't work. The message never carries a token."""


class _HTTPFailed(_Failed):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"GitHub answered with HTTP {status}")


def github_slug(url: str) -> str | None:
    """The repository in a GitHub.com remote URL."""
    found = _GITHUB_ORIGIN.fullmatch(url)
    return found[1] if found else None


def _slug(cwd: str, args: list[str], repo: str | None) -> str | None:
    """``owner/name`` on github.com the command is about; None for another host, ""
    when it can't be told. A pull request's URL says it, else ``repo`` (gh's
    ``[host/]owner/name``), else ``origin``."""
    if found := next((m for a in args if (m := _PR_URL.fullmatch(a))), None):
        return found[2] if found[1].lower() == "github.com" else None
    if repo:
        if slug := github_slug(repo):
            return slug
        if found := re.fullmatch(r"(?:([\w.:-]+)/)?([\w.-]+/[\w.-]+)", repo):
            return found[2] if (found[1] or "github.com").lower() == "github.com" else None
        return ""
    try:
        proc = git.run(["remote", "get-url", "origin"], cwd, check=False)
    except git.GitError:
        return ""
    if proc.returncode != 0:
        return ""
    return github_slug(proc.stdout.strip())


def _connection() -> tuple[bool, str | None]:
    """(whether brindle is, or may be, connected; the account's login). One that can't be
    told counts as connected with no login, so ``gh`` never stands in for it."""
    try:
        login = github_connect.identity()
    except github_connect.ConnectError:
        return True, None
    return login is not None, login


def _gh_is(login: str | None) -> bool:
    return bool(login and git.gh_credential_helper() and (git.gh_login() or "").casefold() == login.casefold())


def needs_rest() -> bool:
    """Whether the connected account needs brindle to handle github.com."""
    connected, login = _connection()
    return connected and not _gh_is(login)


def serves(cwd: str, repo: str | None = None, *, push: bool = False) -> bool:
    """Whether brindle's own sign-in, not ``gh``, answers for this repository."""
    if not needs_rest():
        return False
    if push:
        # Decide only whether to ask git to report the destination. The push itself
        # identifies the repository, even if pushurl changes in the meantime.
        try:
            urls = git.out(["remote", "get-url", "--push", "--all", "origin"], cwd).splitlines()
        except git.GitError:
            return True
        if any(github_slug(url) for url in urls):
            return True
    return _slug(cwd, [], repo or os.environ.get("GH_REPO")) is not None


def available(cwd: str, repo: str | None = None) -> bool:
    """Whether there is anything to run a ``gh`` command with here."""
    return serves(cwd, repo) or bool(shutil.which("gh"))


def _stored_gh_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k.upper() not in _TOKEN_ENV}


def may_be_fork(slug: str) -> bool:
    """Whether ``owner/name`` is a fork, or GitHub can't be asked."""
    try:
        status, answer = github_connect.api("GET", f"repos/{slug}")
    except github_connect.ConnectError:
        return True
    return not (status == 200 and isinstance(answer, dict) and answer.get("fork") is False)


def check_env(cwd: str, env: dict[str, str]) -> dict[str, str]:
    """Use the connected account for a shell check against the same repository."""
    connected, login = _connection()
    if connected and _gh_is(login) and _slug(cwd, [], env.get("GH_REPO")) is not None:
        return _stored_gh_env(env)
    return env


def read(args: list[str], *, cwd: str, **kw) -> subprocess.CompletedProcess:
    return _run(spawn.read, args, cwd, **kw)


def action(args: list[str], *, cwd: str, **kw) -> subprocess.CompletedProcess:
    return _run(spawn.action, args, cwd, **kw)


def _run(gh, args: list[str], cwd: str, *, env: dict[str, str] | None = None,
         exact_head: bool = False, pushed_repo: str | None = None, **kw) -> subprocess.CompletedProcess:
    with github_connect.request_budget(kw.get("timeout")):
        return _dispatch(gh, args, cwd, env, kw, exact_head, pushed_repo)


def _dispatch(gh, args: list[str], cwd: str, env: dict[str, str] | None, kw: dict,
              exact_head: bool, pushed_repo: str | None) -> subprocess.CompletedProcess:
    connected, login = _connection()
    if connected:
        effective_env = os.environ if env is None else env
        words, options = _parse(args)
        repo = pushed_repo or options.get("--repo") or effective_env.get("GH_REPO")
        if words[:1] == ["api"] and len(words) > 1 and (endpoint := _COMMIT_API.fullmatch(words[1])):
            host = options.get("--hostname") or effective_env.get("GH_HOST") or "github.com"
            repo = f"{host}/{endpoint[1]}"
        slug = _slug(cwd, words, repo)
        if slug is not None and not _gh_is(login):
            if pushed_repo == "":
                slug = ""  # sign-in changed during a push whose destination wasn't recorded
            return _serve(args, cwd, slug, words, options, exact_head)
        # gh answers. Leave its choice of upstream intact; on github.com it acts as itself.
        if slug is not None:
            env = _stored_gh_env(effective_env)
    return gh(args, cwd=cwd, **({} if env is None else {"env": env}), **kw)


def _parse(args: list[str]) -> tuple[list[str], dict[str, str]]:
    """The words of a gh command line, and its options (a switch is "")."""
    words, options = [], {}
    rest = iter(args[1:])
    for arg in rest:
        if arg.startswith("-"):
            options[arg] = next(rest, "") if arg in _VALUED else ""
        else:
            words.append(arg)
    return words, options


def _serve(args: list[str], cwd: str, slug: str, words: list[str],
           options: dict[str, str], exact_head: bool) -> subprocess.CompletedProcess:
    try:
        if not slug:
            raise _Failed("couldn't tell which GitHub repository this is")
        out = _answer(cwd, f"repos/{slug}", words, options, exact_head)
        if query := options.get("-q") or options.get("--jq"):
            for key in query.lstrip(".").split("."):
                out = (out or {}).get(key)
    except (_Failed, github_connect.ConnectError, git.GitError, KeyError, IndexError, TypeError, ValueError,
            AttributeError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))
    if not isinstance(out, str):
        out = "" if out is None else json.dumps(out)
    return subprocess.CompletedProcess(args, 0, out, "")


def _call(method: str, path: str, body: dict | None = None, kind: type = dict, ok: tuple = (200,)):
    status, answer = github_connect.api(method, path, body)
    if status not in ok or not isinstance(answer, kind):
        raise _HTTPFailed(status)
    return answer


def _pages(path: str, key: str | None = None, limit: int | None = None) -> list:
    """Every item of a listing (under ``key`` in each page), up to ``limit``."""
    items: list = []
    page = 1
    while limit is None or len(items) < limit:
        answer = _call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}",
                       kind=dict if key else list)
        got = answer[key] if key else answer
        items += got
        if len(got) < 100:
            break
        page += 1
    return items if limit is None else items[:limit]


def _statuses(repo: str, sha: str) -> list[dict] | None:
    """The pages of ``sha``'s commit statuses; None when they can't be read."""
    pages = []
    while True:
        status, answer = github_connect.api("GET", f"{repo}/commits/{sha}/status?per_page=100&page={len(pages) + 1}")
        if status != 200 or not isinstance(answer, dict):
            return None
        pages.append(answer)
        if len(answer["statuses"]) < 100:
            return pages


def _check_runs(repo: str, sha: str) -> list[dict] | None:
    """``sha``'s check runs; None when they can't be read (a pasted token may have no
    way to be granted them), which leaves the pull request itself readable."""
    try:
        return _pages(f"{repo}/commits/{sha}/check-runs", key="check_runs")
    except _Failed:
        return None


def _summary(pr: dict) -> dict:
    """A REST pull request in the names ``gh --json`` gives."""
    return {"number": pr["number"], "url": pr["html_url"], "title": pr["title"], "body": pr.get("body") or "",
            "headRefName": pr["head"]["ref"], "headRefOid": pr["head"]["sha"],
            "baseRefName": pr["base"]["ref"], "baseRefOid": pr["base"]["sha"]}


def _view(repo: str, ref: str, fields: list[str]) -> dict:
    if found := _PR_URL.fullmatch(ref):
        number = found[3]
    elif ref.isdecimal():
        number = ref
    else:
        head = urllib.parse.quote(f"{repo.split('/')[1]}:{ref}", safe="")
        open_ones = _call("GET", f"{repo}/pulls?state=open&head={head}", kind=list)
        if not open_ones:
            raise _Failed(f"no open pull request for {ref}")
        number = open_ones[0]["number"]
    pr = _call("GET", f"{repo}/pulls/{number}")
    out = _summary(pr)
    merged = bool(pr.get("merged"))
    out.update(
        state="MERGED" if merged else pr["state"].upper(),
        mergeable={True: "MERGEABLE", False: "CONFLICTING"}.get(pr.get("mergeable"), "UNKNOWN"),
        isCrossRepository=(pr["head"].get("repo") or {}).get("full_name") != pr["base"]["repo"]["full_name"],
        # Of an open PR, merge_commit_sha is GitHub's trial merge: not a commit it landed as.
        mergeCommit={"oid": pr["merge_commit_sha"]} if merged else None)
    if "commits" in fields:
        out["commits"] = [{"oid": c["sha"]} for c in _pages(f"{repo}/pulls/{number}/commits")]
    if "statusCheckRollup" in fields:
        sha = pr["head"]["sha"]
        runs = _check_runs(repo, sha)
        rollup = [{"name": run["name"], "status": run["status"].upper(),
                   "conclusion": (run.get("conclusion") or "").upper(), "detailsUrl": run.get("details_url"),
                   "startedAt": run.get("started_at"), "completedAt": run.get("completed_at")}
                  for run in runs or []]
        statuses = _statuses(repo, sha)
        if statuses is None or runs is None:
            out["statusesUnknown"] = True
        rollup += [{"context": s["context"], "state": s["state"].upper(), "targetUrl": s.get("target_url")}
                   for page in statuses or [] for s in page["statuses"]]
        out["statusCheckRollup"] = rollup
    return out


def _list(repo: str, options: dict[str, str], exact_head: bool) -> list[dict]:
    """``gh pr list``: the open pull requests, or those holding the commit ``--search`` names."""
    limit = int(options.get("--limit") or 30)
    sha = options.get("--search")
    if not sha:
        return [_summary(pr) for pr in _pages(f"{repo}/pulls?state=open", limit=limit)]
    try:
        found = _pages(f"{repo}/commits/{sha}/pulls")
    except _HTTPFailed as e:
        if not exact_head or e.status != 422:
            raise
        # An unpushed commit may be unknown to GitHub. Establish whether
        # it heads an open PR using a separate, successful listing.
        found = [pr for pr in _pages(f"{repo}/pulls?state=open") if pr["head"]["sha"] == sha]
    return [_summary(pr) for pr in found if pr["state"] == "open"][:limit]


def _answer(cwd: str, repo: str, words: list[str], options: dict[str, str], exact_head: bool):
    """What gh would print for ``words``, as a value. ``_Failed`` for what brindle's
    app may not do (a repository's settings) or doesn't know."""
    if words[:1] == ["api"] and len(words) > 1 and (endpoint := _COMMIT_API.fullmatch(words[1])):
        sha = endpoint[2]
        if endpoint[3] == "check-runs":
            runs = _check_runs(repo, sha)
            return [{"check_runs": runs or [], "unreadable": runs is None}]
        return _statuses(repo, sha) or [{"unreadable": True, "state": "pending", "total_count": 0, "statuses": []}]
    command = words[:2]
    if command == ["pr", "view"]:
        return _view(repo, words[2], options.get("--json", "").split(","))
    if command == ["pr", "list"]:
        return _list(repo, options, exact_head)
    if command == ["pr", "create"]:
        head = options["--head"]
        title = options.get("--title") or git.out(["log", "-1", "--format=%s", head], cwd)   # --fill
        return _call("POST", f"{repo}/pulls", {"title": title, "head": head, "base": options["--base"],
                                               "body": options.get("--body", ""), "draft": "--draft" in options},
                     ok=(201,))["html_url"]
    if command == ["pr", "merge"]:
        number = _PR_URL.fullmatch(words[2])[3]
        # The merge request alone lets an admin's token past a required review or check:
        # merge only what GitHub itself calls clear, as `gh pr merge` does.
        if _call("GET", f"{repo}/pulls/{number}").get("mergeable_state") not in ("clean", "unstable", "has_hooks"):
            raise _Failed(MERGE_UNAVAILABLE)
        status, answer = github_connect.api("PUT", f"{repo}/pulls/{number}/merge",
                                           {"sha": options.get("--match-head-commit"), "merge_method": "squash"})
        if status in (405, 422):
            raise _Failed(MERGE_UNAVAILABLE)
        if status != 200 or not isinstance(answer, dict) or answer.get("merged") is not True:
            raise _Failed(f"GitHub refused the merge (HTTP {status})")
        return ""
    if command == ["pr", "edit"]:
        _call("PATCH", f"{repo}/pulls/{_PR_URL.fullmatch(words[2])[3]}", {"body": options["--body"]})
        return ""
    raise _Failed("brindle's GitHub sign-in can't do that")
