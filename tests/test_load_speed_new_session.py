"""The New session page opens at once, and a new session's start overlaps what it can.

The page's reads (GET /repos, GET /sessions per repo, GET /providers/usable)
run no git and no provider CLI on the request path; a start in a new worktree
fetches origin while its checks run."""

import asyncio
import json
import math
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from brindle import bus, git, providers, scratch, session_sync, spawn, tmux, workspaces
from brindle.daemon import routes_actions, routes_read
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.service import sessions as svc

TOKEN = "t" * 43


def _request(method: str, path: str, payload: dict | None = None, **query: str) -> tuple[int, object]:
    raw = json.dumps(payload).encode() if payload is not None else b""

    async def ask():
        sent = []

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            sent.append(message)

        headers = [(b"authorization", f"Bearer {TOKEN}".encode())]
        if payload is not None:
            headers.append((b"content-type", b"application/json"))
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(),
                 "query_string": urlencode(query).encode(), "root_path": "", "server": ("127.0.0.1", 8123),
                 "client": ("127.0.0.1", 50000), "headers": headers}
        await build_app(TOKEN)(scope, receive, send)
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return sent[0]["status"], json.loads(body)

    return asyncio.run(ask())


def _get(path: str, **query: str) -> tuple[int, object]:
    return _request("GET", path, **query)


def _chat(db, ws: Workspace, agent_id: str, status: str = "running", created: float = 0.0,
          pane: str = "%1") -> Agent:
    agent = Agent(agent_id, ws.id, "supervisor", "claude", None, "interactive", status, pane, None,
                  created or time.time(), tmux_server=tmux.current_server())
    db.add_agent(agent)
    return agent


def _panes(up: set[str]):
    snap = tmux.PaneSnapshot(tmux.current_server())
    snap.update({p: True for p in up})
    return snap


def test_project_list_leaves_out_gone_and_temp_repos_unless_a_session_runs_there(db, tmp_path, monkeypatch):
    temp = tmp_path / "T"
    monkeypatch.setattr(routes_read, "TEMP_ROOTS", (f"{temp}/",), raising=False)
    up = {"%2", "%3", "%5"}
    monkeypatch.setattr(tmux, "list_panes", lambda server=None: _panes(up))

    def project(path, used, *, on_disk=True, chat=None) -> str:
        if on_disk:
            (path / ".git").mkdir(parents=True)
        ws = Workspace(f"{path.name}/root", str(path), "root", "root", "main", "main", str(path), None,
                       f"brindle-{path.name}", used)
        db.add_workspace(ws)
        if chat:
            _chat(db, ws, f"chat-{path.name}", status=chat[0], created=used, pane=chat[1])
        return str(path)

    old = project(tmp_path / "projects" / "old", 1.0)
    new = project(tmp_path / "projects" / "new", 3.0)
    project(tmp_path / "projects" / "gone", 5.0, on_disk=False)       # deleted since
    project(temp / "bench-idle", 6.0)                                 # a benchmark's, nothing running
    bench = project(temp / "bench-live", 2.0, chat=("running", "%2"))   # a temp repo with a session running
    # Its chat marked failed (a brief not confirmed) while its pane still runs: running.
    failing = project(temp / "bench-failing", 2.5, chat=("failed", "%3"))
    project(temp / "bench-ended", 2.7, chat=("running", "%4"))        # its pane is gone, its row not yet updated
    project(scratch.scratch_dir() / "idle", 7.0, on_disk=False)       # a scratch session, paused
    live_scratch = project(scratch.scratch_dir() / "live", 0.5, on_disk=False, chat=("running", "%5"))

    def listed() -> list[str]:
        code, rows = _get("/v1/repos")
        assert code == 200
        return [r["repo_root"] for r in rows]

    # The three last used first (3.0, 2.5, 2.0), then the rest A-Z ("live" before "old", though "old" is newer).
    assert listed() == [new, failing, bench, live_scratch, old]
    up.discard("%3")        # that session's chat exits
    assert listed() == [new, bench, old, live_scratch]
    # New work in an older repo moves it to the top.
    db.add_workspace(Workspace("old/later", old, "later", "worktree", "later", "main", old, None, "brindle-old-later", 9.0))
    assert listed() == [old, new, bench, live_scratch]


def test_new_session_page_reads_run_no_git_or_cli_and_share_one_tmux_look(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    _chat(db, ws, "chat1")
    ran = []

    def no_process(argv, **kw):
        ran.append(argv)
        return SimpleNamespace(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(spawn, "read", no_process)
    monkeypatch.setattr(spawn, "action", no_process)
    looks = []

    def list_panes(server=None):
        looks.append(1)
        snap = tmux.PaneSnapshot(tmux.current_server())
        snap["%1"] = True
        return snap

    monkeypatch.setattr(tmux, "list_panes", list_panes)
    monkeypatch.setattr(routes_read, "PANE_VIEW_MAX_AGE", math.inf, raising=False)
    answers, asked, refreshes = [[]], [], []

    def usable(root):
        asked.append((root, providers.probing()))
        return list(answers[-1])

    monkeypatch.setattr(svc, "usable_providers", usable)
    monkeypatch.setattr(routes_read, "_start_usable_refresh", refreshes.append, raising=False)
    root = str(repo)

    # Every repo's sessions, as the app reads them after each event: one look at tmux for them all.
    for _ in range(3):
        code, rows = _get("/v1/sessions", repo=root)
        assert code == 200 and [r["id"] for r in rows] == ["chat1"]
    assert len(looks) == 1
    bus.publish(db, "agent.status", agent_id="chat1", repo_root=root)     # something happened: look again
    assert [r["id"] for r in _get("/v1/sessions", repo=root)[1]] == ["chat1"] and len(looks) == 2

    # The CLIs: answered without running one, then worked out behind the reply.
    def usable_now():
        return _get("/v1/providers/usable", repo=root)[1]["usable"]

    def published():
        return [e["payload"]["usable"] for e in bus.tail(db, kinds=("providers.usable",))]

    assert usable_now() == [] and asked == [(root, False)] and refreshes == [root]
    routes_read._run_usable_refresh(root)        # what the background thread runs: nothing changed
    assert asked[-1] == (root, True) and published() == []
    # Signed in to Codex in Settings, back on New session a moment later: told at once from
    # the last answer, and checked again behind it.
    answers.append(["codex"])
    assert usable_now() == [] and refreshes == [root, root]
    assert usable_now() == [] and refreshes == [root, root]     # asked again meanwhile: one more waits
    routes_read._run_usable_refresh(root)
    assert published() == [["codex"]]            # the page hears it and asks again
    assert refreshes == [root, root, root]       # and the waiting check follows the one that ran
    routes_read._run_usable_refresh(root)
    assert published() == [["codex"]]            # the same answer again says nothing
    assert _get("/v1/providers/usable", repo=root) == (200, {"usable": ["codex"], "default": "codex"})
    assert ran == []


@pytest.mark.variant("every test reopens the DB, but none notices the setup re-run on each open (a burst's queueing)")
def test_each_request_opens_the_db_without_setting_it_up_again(db, monkeypatch):
    """The daemon opens a DB per request: one this process set up, its schema
    unchanged, opens without the setup (whose reads queued a burst of
    requests), with its foreign keys still on; a changed schema is set up again."""
    from brindle import db as dbm

    runs, real = [], dbm.DB._migrate
    monkeypatch.setattr(dbm.DB, "_migrate", lambda self: runs.append(1) or real(self))
    for _ in range(2):
        again = dbm.DB()
        assert again.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        again.conn.close()
    assert runs == []
    db.conn.execute("CREATE TABLE added_by_another_brindle (x)")     # another process's migration
    dbm.DB().conn.close()
    assert runs == [1]


class _Stop(Exception):
    """Where the test stops a start: once its worktree would be made."""


def test_new_worktree_start_fetches_while_its_checks_run(db, repo, monkeypatch):
    checks_on, fetch_on = threading.Event(), threading.Event()
    overlapped = []

    def blockers(db_, repo_, provider):
        checks_on.set()
        overlapped.append(fetch_on.wait(5))     # the fetch is under way while the checks run
        return None

    def fresh_start(root):
        fetch_on.set()
        checks_on.wait(5)
        return git.out(["rev-parse", "HEAD"], root)

    def create(*a, **k):
        raise _Stop

    monkeypatch.setattr(routes_actions, "session_blockers", blockers)
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "supervisor_provider", lambda root, provider=None: "claude")
    monkeypatch.setattr(session_sync, "fresh_start", fresh_start)
    monkeypatch.setattr(workspaces, "create", create)
    with pytest.raises(_Stop):
        routes_actions.start_session(db, {}, {"repo": str(repo), "choice": "n"})
    assert overlapped == [True]


@pytest.mark.parametrize("fails", [False, True])
def test_start_answers_once_the_session_row_exists_and_launches_behind_it(db, repo, monkeypatch, fails):
    """The reply names the new session while its CLI is still launching; a launch that then fails
    leaves the session failed with the reason on the bus, not an error nobody is waiting on."""
    from brindle import agents

    holding, release, done = threading.Event(), threading.Event(), threading.Event()

    def launch(own, agent, ws, **kw):
        holding.set()
        assert release.wait(5)
        try:
            if fails:
                raise agents.AgentError("claude isn't installed")
            spawn.read(["git", "--version"])        # Busy, were the answered request's deadline still on it
            own.update_agent(agent.id, tmux_window="%1", tmux_server="brindle-x")
        finally:
            done.set()

    monkeypatch.setattr(routes_actions, "session_blockers", lambda *a: None)
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "supervisor_provider", lambda root, provider=None: "claude")
    monkeypatch.setattr(svc, "preflight", lambda *a: [])
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(svc, "cull_detached", lambda root=None: None)
    git.run(["remote", "remove", "origin"], repo)       # its fetch is an action, which lifts the deadline
    with spawn.deadline(30) as request:
        got = routes_actions.start_session(db, {}, {"repo": str(repo)})
    request.stop("the request ended")       # as the Deadlines middleware does once it has answered
    assert holding.wait(5) and not done.is_set()      # answered before the launch finished
    assert db.get_agent(got["id"]).status == "starting"
    assert not bus.tail(db, kinds=("agent.pane_registered",), root_id=got["id"])
    release.set()
    assert done.wait(5)
    for t in threading.enumerate():
        if t.name.startswith("brindle-launch-"):
            t.join(5)       # its failure is recorded before the thread ends
    if fails:
        failed = db.get_agent(got["id"])
        assert (failed.status, failed.failed_why) == ("failed", "launch: claude isn't installed")
        assert not bus.tail(db, kinds=("agent.pane_registered",), root_id=got["id"])
    else:
        assert db.get_agent(got["id"]).tmux_window
        # The event carries the pane and the session's row, so the app can show it before any snapshot lists it.
        [event] = bus.tail(db, kinds=("agent.pane_registered",), root_id=got["id"])
        assert (event["payload"].get("window"), event["payload"].get("tmux_server")) == ("%1", "brindle-x")
        [listed] = event["payload"]["row"]["agents"]
        assert (listed["id"], listed["window"]) == (got["id"], "%1")


@pytest.mark.variant("regression: deferred launch runs spawn.read after Deadlines stops the POST /v1/sessions deadline")
def test_deferred_launch_survives_request_end(db, repo, monkeypatch):
    """POST /v1/sessions answers before the deferred launch runs; Deadlines stops
    the request's spawn deadline when the response finishes, so the deferred
    launch must not inherit it and its first spawn.read must still succeed."""
    from brindle import agents

    release, done = threading.Event(), threading.Event()
    reads: list[int] = []

    def launch(own, agent, ws, **kw):
        assert release.wait(5)
        try:
            reads.append(spawn.read([sys.executable, "-c", "pass"]).returncode)
            own.update_agent(agent.id, tmux_window="%1", tmux_server="brindle-x")
        finally:
            done.set()

    monkeypatch.setattr(routes_actions, "session_blockers", lambda *a: None)
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(git, "has_remote", lambda path: False)
    monkeypatch.setattr(svc, "supervisor_provider", lambda root, provider=None: "claude")
    monkeypatch.setattr(svc, "preflight", lambda *a: [])
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(svc, "cull_detached", lambda root=None: None)
    try:
        # Response finishes before release is set, so Deadlines has already stopped
        # the request deadline before the deferred launch runs its first spawn.read.
        status, got = _request("POST", "/v1/sessions", {"repo": str(repo)})
        assert status == 200
    finally:
        release.set()
    assert done.wait(5)
    for t in threading.enumerate():
        if t.name == f"brindle-launch-{got['id'][:4]}":
            t.join(5)
    agent = db.get_agent(got["id"])
    assert reads == [0]
    assert agent.status != "failed" and agent.failed_why is None
    assert agent.tmux_window == "%1"
    assert bus.tail(db, kinds=("agent.pane_registered",), root_id=got["id"])
