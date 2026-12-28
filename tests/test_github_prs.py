"""Pull requests and CI with brindle's own GitHub sign-in, no ``gh``: the real
connection and ``workspaces``/``github_checks`` code against a fake GitHub."""

from __future__ import annotations

import asyncio
import contextvars
import json
import shutil
import urllib.parse
from types import SimpleNamespace

import pytest
from conftest import sh
from test_autopilot import add_agent
from test_github_connect import _HelpersItem

from brindle import autopilot, git, github_checks, github_connect, github_prs, keystore, spawn, workspaces
from brindle.config import RepoConfig
from brindle.daemon import auth, holds, peer, routes_actions, session_review

TOKEN = "not-a-real-token-just-a-fixture"
HEAD = "a" * 40
BASE = "b" * 40
PR = "https://github.com/octo/demo/pull/7"


class _GitHub:
    """One repository's REST answers; a merge takes effect."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.runs = [{"name": "tests", "status": "completed", "conclusion": "success"}]
        self.statuses = 200
        self.fork = False
        self.checks = 200
        self.contexts: list[dict] = []     # legacy commit statuses
        self.head = HEAD
        self.pr = None
        self.lookup_status = 200
        self.list_status = 200
        self.merge_status = 200

    def __call__(self, url, token, data=None, *, limit=0, method=None):
        if url.endswith("/user"):
            return 200, {}, {"login": "octo"}
        assert token == TOKEN
        if url.endswith("/repos/octo/demo"):
            return 200, {}, {"fork": self.fork}
        parts = urllib.parse.urlsplit(url)
        if not parts.path.startswith("/repos/octo/demo/"):
            return 404, {}, {}
        path = parts.path.removeprefix("/repos/octo/demo/")
        method = method or ("POST" if data else "GET")
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        if (method, path) == ("POST", "pulls"):
            self.pr = {"number": 7, "html_url": PR, "title": body["title"], "body": body["body"], "state": "open",
                       "merged": False, "mergeable": True, "mergeable_state": "clean", "merge_commit_sha": "c" * 40,
                       "head": {"ref": body["head"], "sha": self.head, "repo": {"full_name": "octo/demo"}},
                       "base": {"ref": body["base"], "sha": BASE, "repo": {"full_name": "octo/demo"}}}
            return 201, {}, self.pr
        if (method, path) == ("GET", "pulls/7"):
            return 200, {}, self.pr
        if (method, path) == ("GET", "pulls"):
            return self.list_status, {}, [self.pr] if self.pr and self.pr["state"] == "open" else []
        if (method, path) == ("PUT", "pulls/7/merge"):
            if body["sha"] != self.pr["head"]["sha"]:
                return 409, {}, {}
            if self.merge_status != 200:
                return self.merge_status, {}, {}
            self.pr.update(state="closed", merged=True)
            return 200, {}, {"merged": True}
        if (method, path) == ("GET", "pulls/7/commits"):
            return 200, {}, [{"sha": HEAD}]
        if path.endswith("/check-runs"):
            return self.checks, {}, {"total_count": len(self.runs), "check_runs": self.runs}
        if path.endswith("/status"):
            state = self.contexts[0]["state"] if self.contexts else "pending"    # GitHub's combined state
            return self.statuses, {}, {"state": state, "total_count": len(self.contexts), "statuses": self.contexts}
        if path.endswith("/pulls"):        # the pull requests holding a commit
            return self.lookup_status, {}, [self.pr] if self.pr else []
        raise AssertionError((method, path))


@pytest.fixture
def github(brindle_home, monkeypatch, real_github_lookups):
    api = _GitHub()
    monkeypatch.setattr(github_connect, "_http", api)
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None if name == "gh" else which(name, *a, **kw))
    monkeypatch.setattr(git, "background_fetch", lambda *a, **k: False)     # no network
    for start in ("read", "action"):
        real = getattr(spawn, start)

        def no_gh(args, *a, _real=real, **kw):
            assert args[0] != "gh", args
            return _real(args, *a, **kw)

        monkeypatch.setattr(spawn, start, no_gh)
    github_connect.connect_token(TOKEN)
    return api


@pytest.fixture
def checkout(repo):
    sh("git remote set-url origin https://github.com/octo/demo.git", repo)
    return str(repo)


def test_connected_without_gh_opens_follows_and_merges_a_pull_request(db, repo, checkout, github, monkeypatch):
    ws = workspaces.create(db, checkout, "feat/x").workspace
    (repo / ".brindle" / "worktrees" / "feat" / "x" / "new.txt").write_text("new\n")
    sh("git add -A && git commit -q -m 'Add a file'", ws.path)
    run = git.run

    def git_command(args, *a, **kw):
        if "push" in args:
            return SimpleNamespace(returncode=0, stdout=(
                "To fix a rejected push, check branch protection\n"
                "To ssh://git@ssh.github.com:443/octo/demo\n"
                "*\tHEAD:refs/heads/feat/x\t[new branch]\nDone\n"))
        return run(args, *a, **kw)

    monkeypatch.setattr(git, "run", git_command)
    monkeypatch.setenv("GH_REPO", "enterprise.example/octo/other")
    git.run(["remote", "set-url", "--push", "origin", "https://github.com/octo/demo.git"], ws.path)
    git.run(["remote", "set-url", "origin", "https://enterprise.example/octo/other.git"], ws.path)

    git.run(["remote", "add", "upstream", "https://github.com/original/demo.git"], ws.path)
    assert workspaces.open_pull_request(ws, body="text") is None      # a fork: never opened inside it
    assert not any(method == "POST" for method, _path, _body in github.calls)
    git.run(["remote", "remove", "upstream"], ws.path)
    assert workspaces.open_pull_request(ws, body="text") is None      # fetched from one, pushed to another
    git.run(["remote", "set-url", "origin", "https://github.com/octo/demo.git"], ws.path)
    github.fork = True       # a plain clone of a fork has no upstream remote
    assert workspaces.open_pull_request(ws, body="text") is None
    github.fork = False
    assert not any(method == "POST" for method, _path, _body in github.calls)
    assert workspaces.open_pull_request(ws, body="text") == PR
    monkeypatch.setenv("GH_REPO", "https://github.com/octo/other")
    git.run(["remote", "set-url", "origin", "https://github.com/octo/demo.git"], ws.path)
    assert workspaces.open_pull_requests_at_head(HEAD, ws.path) is None
    monkeypatch.delenv("GH_REPO")
    created = next(body for method, path, body in github.calls if method == "POST")
    assert (created["head"], created["base"], created["title"]) == ("feat/x", "main", "Add a file")
    assert workspaces.open_pull_requests_at_head(HEAD, ws.path)[0]["url"] == PR

    state = session_review.pr_state_of(PR, workspaces.pull_request_checks(PR, ws.path))
    assert state["state"] == "ready" and state["head_sha"] == HEAD
    assert workspaces.pull_request_merge_commit(PR, ws.path) is None     # not GitHub's trial merge
    github.merge_status = 405
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.merge_pull_request(PR, ws.path, HEAD)
    assert github.pr["state"] == "open"
    github.merge_status = 200
    github.pr["mergeable_state"] = "blocked"        # a required review: an admin's PUT would get past it
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.merge_pull_request(PR, ws.path, HEAD)
    assert github.pr["state"] == "open"
    github.pr["mergeable_state"] = "clean"
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.merge_pull_request(PR, ws.path, BASE)
    assert github.pr["state"] == "open"
    workspaces.merge_pull_request(PR, ws.path, HEAD)
    assert workspaces.merged_pull_request(PR, ws.path) is not None
    assert workspaces.pull_request_merge_commit(PR, ws.path) == "c" * 40


@pytest.mark.parametrize("conclusion, statuses, verdict, line", [
    pytest.param("success", 200, "success", "ready",
                 marks=pytest.mark.variant("readable statuses and green checks pass")),
    pytest.param("success", 403, None, "unknown",
                 marks=pytest.mark.variant("statuses the app may not read must never count as a pass")),
    pytest.param("failure", 403, "failure", "failed",
                 marks=pytest.mark.variant("a failed check run shows even with statuses unreadable")),
    pytest.param("success", 200, None, "unknown", id="check-runs-unreadable"),
])
def test_connected_without_gh_reads_ci_results(checkout, github, conclusion, statuses, verdict, line):
    github.runs[0]["conclusion"], github.statuses = conclusion, statuses
    if conclusion == "success" and verdict is None and statuses == 200:
        github.checks = 403
    github("https://api.github.com/repos/octo/demo/pulls", TOKEN,
           json.dumps({"title": "t", "body": "", "head": "feat/x", "base": "main"}).encode())
    env = github_checks.remote_gh_env(checkout, "origin")

    assert github_checks.pr_head_sha(checkout, "7", env) == HEAD
    assert github_checks.commit_ci_state(checkout, HEAD, env) == verdict
    passed, _out, completed = github_checks.brindle_check(checkout, "gh pr checks 7", "7", HEAD, env)
    assert (passed, completed) == (verdict == "success", verdict is not None)
    # A form brindle can't answer gets no verdict, and gh (perhaps another account) doesn't run it.
    assert github_checks.brindle_check(checkout, "gh pr checks 7 && true", "7", HEAD, env)[2] is False
    assert session_review.pr_state_of(PR, workspaces.pull_request_checks(PR, checkout))["state"] == line


@pytest.mark.parametrize("target, contexts, status", [
    pytest.param("7", [{"context": "ci/legacy", "state": "failure"}], "failed",
                 marks=pytest.mark.variant("green check runs must not outvote a failed commit status")),
    pytest.param("7", [{"context": "ci/legacy", "state": "success"}], "passed",
                 marks=pytest.mark.variant("readable statuses and green checks confirm the milestone")),
    pytest.param("origin/main", [], "rejected", marks=pytest.mark.variant(
        "green branch CI cannot verify PR checks for a milestone with no bound PR")),
])
def test_after_push_milestone_without_gh_reads_statuses_too(db, repo, checkout, github, monkeypatch,
                                                            target, contexts, status):
    ws = workspaces.adopt_root(db, checkout)
    add_agent(db, ws, "boss")
    db.add_autopilot("boss")
    base = git.head(ws.path)
    (repo / "fix.txt").write_text("fix\n")
    sh("git add -A && git commit -q -m fix", ws.path)
    github.contexts, github.head = contexts, git.head(ws.path)
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: github.head)     # no network
    monkeypatch.setattr(git, "background_fetch", lambda *a, **k: True)     # the pushed head is here already
    monkeypatch.setattr(autopilot, "run_check", lambda *a, **k: pytest.fail("gh ran the check"))
    cmd = "gh pr checks 7 --watch" if target.isdecimal() else "gh pr checks"
    items = [("CI", cmd, None, None, None, None, target)]
    if status == "rejected":
        with pytest.raises(autopilot.AutopilotError):
            autopilot.set_goal(db, "boss", "Publish", items)
        other = workspaces.create(db, checkout, "attached").workspace
        db.add_session_repo("boss", "other", checkout, other.branch)
        git.run(["config", "extensions.worktreeConfig", "true"], checkout)
        git.run(["config", "--worktree", "remote.ci.url", "https://enterprise.example/octo/demo"], checkout)
        git.run(["config", "--worktree", "remote.ci.url", "https://github.com/octo/demo"], other.path)
        with pytest.raises(autopilot.AutopilotError):
            autopilot.set_goal(db, "boss", "Publish", [("CI", cmd, None, None, "other", None, "ci/main")])
        assert not db.milestones("boss")
        return
    autopilot.set_goal(db, "boss", "Publish", items)
    autopilot.wait_for_push(db, db.milestones("boss")[0], target, github.head, base, source="Fix")
    if target.isdecimal():
        github("https://api.github.com/repos/octo/demo/pulls", TOKEN,
               json.dumps({"title": "t", "body": "", "head": "main", "base": "main"}).encode())

    autopilot._verify_push(db, db.milestones("boss")[0], ws, RepoConfig(), target)

    assert db.milestones("boss")[0].status == status
    if target.isdecimal():
        rollup = session_review.pr_state_of(PR, workspaces.pull_request_checks(PR, ws.path))
        assert rollup["state"] == {"failed": "failed", "passed": "ready"}[status]


@pytest.mark.parametrize("hidden", [
    pytest.param("keychain", marks=pytest.mark.variant("under the app the token must never leave the daemon")),
    "unreadable",
])
def test_a_process_without_the_token_has_the_daemon_make_the_request(db, checkout, github, monkeypatch, hidden):
    daemon = [True]
    unreadable = hidden == "unreadable"
    if unreadable:      # Codex's sandbox: the store can't be read, and gh is signed in as someone else
        readable = keystore.FileStore.load

        def load(store):
            if not daemon[0]:
                raise PermissionError("denied by the sandbox")
            return readable(store)

        monkeypatch.setattr(keystore.FileStore, "load", load)
        monkeypatch.setattr(git, "gh_credential_helper", lambda: "!gh auth git-credential")
        monkeypatch.setattr(git, "gh_login", lambda: "hubot")
    else:               # under the app: the token is in the helper daemon's keychain item
        monkeypatch.setattr(github_connect, "is_helper", lambda: daemon[0])
        monkeypatch.setattr(github_connect, "_item", _HelpersItem)
        monkeypatch.setattr(_HelpersItem, "items", {})
        github_connect.connect_token(TOKEN)
    answers = []

    def serve(handler, body):
        daemon[0] = True
        try:
            answers.append(handler(db, {}, body))
            return answers[-1]
        finally:
            daemon[0] = False

    def ask(path, body, seconds):
        assert path == github_connect.REQUEST_PATH
        return serve(routes_actions.github_request, body)

    def as_person(method, body, path):
        assert path == github_connect.WRITE_PATH
        return serve(routes_actions.github_write, body)

    monkeypatch.setattr(holds, "call", ask)
    monkeypatch.setattr(github_connect, "_daemon", as_person)
    daemon[0] = False

    assert workspaces.open_pull_requests_at_head(HEAD, checkout) == []
    github_prs.action(["gh", "pr", "create", "--base", "main", "--head", "main", "--title", "A change", "--body", "Why."],
                      cwd=checkout)
    assert github.pr["title"] == "A change"
    workspaces.merge_pull_request(PR, checkout, HEAD)
    assert github.pr["merged"] and TOKEN not in json.dumps(answers)

    # The route an agent's processes reach changes nothing, and they don't get to the one that does.
    with pytest.raises(routes_actions.ServiceError):
        routes_actions.github_request(db, {}, {"method": "PUT", "path": "repos/octo/demo/pulls/7/merge"})
    reached, sent = [], []

    async def served(scope, receive, send):
        reached.append(scope["path"])

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(peer, "agent_caller", lambda pid: "an agent's process")
    guard = auth.Guard(served, "the-daemons-token")
    for path in (github_connect.REQUEST_PATH, github_connect.WRITE_PATH):
        asyncio.run(guard({"type": "http", "method": "POST", "path": path, peer.PEER_PID: 4242,
                           "headers": [(b"authorization", b"Bearer the-daemons-token")]}, None, send))
    assert reached == [github_connect.REQUEST_PATH] and sent[0]["status"] == 403

    monkeypatch.setattr(holds, "call", lambda *a: None)     # no daemon to say: nobody stands in
    github.calls.clear()
    assert workspaces.open_pull_requests_at_head(HEAD, checkout) is None and not github.calls


def test_a_refusal_of_a_replaced_token_keeps_the_new_connection(github, monkeypatch):
    real, renewed = github_connect.credential, "another-fixture-token"

    def reconnect_after_reading():     # the person connects again while the old token is on its way
        got = real()
        github_connect.connect_token(renewed)
        return got

    monkeypatch.setattr(github_connect, "_http",
                        lambda url, *a, **k: (200, {}, {"login": "octo"}) if url.endswith("/user") else (401, {}, {}))
    monkeypatch.setattr(github_connect, "credential", reconnect_after_reading)
    assert github_connect.api("GET", "repos/octo/demo/pulls")[0] == 401
    assert real() == ("octo", renewed)


def test_a_stopped_request_merges_nothing(checkout, github):
    with spawn.deadline(30) as stopped:
        stopped.stop()
        with pytest.raises(workspaces.WorkspaceError):
            workspaces.merge_pull_request(PR, checkout, HEAD)
    assert not github.calls


@pytest.mark.variant("a stopped daemon write must refuse even when no caller-side check ran")
def test_a_stopped_daemon_request_merges_nothing(db, github):
    github.pr = {"state": "open", "head": {"sha": HEAD}}
    with spawn.deadline(30) as stopped:
        stopped.stop()
        with pytest.raises(routes_actions.ServiceError):
            routes_actions.github_write(db, {}, {
                "method": "PUT", "path": "repos/octo/demo/pulls/7/merge", "body": {"sha": HEAD},
            })
    assert not github.calls
    assert github.pr["state"] == "open"


@pytest.mark.parametrize("status, expected", [
    pytest.param(403, None, marks=pytest.mark.variant("failed confirmation leaves HTTP 422 inconclusive")),
    pytest.param(200, [], marks=pytest.mark.variant("a successful open-PR listing can confirm an unpushed head is absent")),
])
def test_unprocessable_commit_lookup_requires_confirmation(checkout, github, status, expected):
    github.lookup_status = 422
    github.list_status = status
    assert workspaces.open_pull_requests_at_head(HEAD, checkout) == expected


@pytest.mark.parametrize("via_daemon", [False, pytest.param(True, marks=pytest.mark.variant(
    "the daemon must enforce the caller's remaining budget even in a new request context"))])
def test_rest_pages_share_the_command_budget(db, checkout, github, monkeypatch, via_daemon):
    clock = [100.]
    monkeypatch.setattr(github_connect, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    pages = []

    def http(url, *args, **kwargs):
        pages.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["page"][0])
        if not via_daemon:
            clock[0] += 5
        return 200, {}, {"check_runs": [{}] * 100 if len(pages) == 1 else []}

    monkeypatch.setattr(github_connect, "_http", http)
    if via_daemon:
        monkeypatch.setattr(github_connect, "_load", lambda: {"storage": "keychain"})
        monkeypatch.setattr(github_connect, "is_helper", lambda: False)
        monkeypatch.setattr(github_connect, "credential", lambda: ("octo", TOKEN))

        def ask(path, body, seconds):
            if pages:
                clock[0] += 5   # the remaining time elapsed before the daemon accepted the next page
            try:
                return contextvars.Context().run(routes_actions.github_request, db, {}, body)
            except routes_actions.ServiceError:
                return None

        monkeypatch.setattr(holds, "call", ask)

    args = ["gh", "api", f"repos/octo/demo/commits/{HEAD}/check-runs", "--repo", "octo/demo"]
    budget = 5
    result = github_prs.read(args, cwd=checkout, timeout=budget)
    assert result.returncode != 0
    assert pages == ["1"]


@pytest.mark.parametrize("gh_login, served", [("octo", False), pytest.param(
    "hubot", True, marks=pytest.mark.variant("gh signed in as another account must never be used"))])
def test_gh_runs_only_as_the_connected_account(checkout, github, monkeypatch, gh_login, served):
    monkeypatch.setattr(git, "gh_credential_helper", lambda: "!gh auth git-credential")
    monkeypatch.setattr(git, "gh_login", lambda: gh_login)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: "/usr/bin/gh")
    ran = []

    def gh(args, **kw):
        ran.append(kw["env"])
        # gh defaults to upstream in this fork. Only upstream has the PR.
        prs = [] if "GH_REPO" in kw["env"] else [{"headRefOid": HEAD, "url": PR}]
        return SimpleNamespace(returncode=0, stdout=json.dumps(prs))

    monkeypatch.setenv("GH_TOKEN", "someone-elses")
    monkeypatch.setenv("GITHUB_TOKEN", "another-account")
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setattr(spawn, "read", gh)
    monkeypatch.setattr(git, "run", lambda *a, **k: type("P", (), {
        "returncode": 0, "stdout": "git@github.com:octo/demo.git\n"})())
    github.pr = None
    if not served:
        assert github_checks.brindle_check(checkout, "gh pr checks", "origin/main", HEAD, {}) is None
    found = workspaces.open_pull_requests_at_head(HEAD, checkout)
    assert [pr["url"] for pr in found] == ([] if served else [PR])
    assert bool(ran) is not served and all("GH_TOKEN" not in env for env in ran)

    def start(cmd, *, env, **kwargs):
        has_env_token = "GH_TOKEN" in env or "GITHUB_TOKEN" in env
        return SimpleNamespace(returncode=int(has_env_token), communicate=lambda **kw: ("", ""))

    monkeypatch.setattr(spawn, "start", start)
    env = {"GH_REPO": "github.com/octo/demo", "GH_HOST": "github.com", "BRINDLE_PUSHED_SHA": HEAD}
    assert autopilot.run_check("gh pr checks 7", checkout, env, 5)[0] is not served
