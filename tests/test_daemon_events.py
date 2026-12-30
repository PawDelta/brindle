import pytest
from conftest import run_scenario
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from brindle import bus
from brindle.daemon import auth
from brindle.daemon.app import build_app
from brindle.daemon.auth import WS_UNAUTHORIZED

TOKEN = "t" * 43


def _open_readiness_prs(db, count):
    from brindle.db import Agent, Workspace
    for n in range(count):
        key = str(n)
        db.add_workspace(Workspace(key, "/repo", key, "worktree", key, "main", "/repo", None, key, 0))
        db.add_agent(Agent(key, key, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES (?, ?, ?, 0)",
                        (key, key, f"https://github.com/o/r/pull/{n}"))


def _readiness_reuses_unchanged_sessions(db, tmp_path, monkeypatch, gitlink, outcome="none"):
    import time
    from types import SimpleNamespace
    from brindle import git, spawn, workspaces
    from brindle.daemon import routes_actions, session_review as review
    from brindle.db import Agent, Workspace
    private = tmp_path / ".git"
    (private / "refs/heads").mkdir(parents=True)
    (private / "HEAD").write_text("ref: refs/heads/s")
    (private / "refs/heads/s").write_text("a" * 40)
    (private / "refs/heads/main").write_text("b" * 40)
    tracked = tmp_path / "src" / "file.py"
    tracked.parent.mkdir()
    tracked.write_text("original")
    db.add_workspace(Workspace("w", str(tmp_path), "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))
    db.add_agent(Agent("s", "w", "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    db.add_autopilot("s")
    db.update_autopilot("s", state="done")
    reads = []
    mode, name = ("160000", "src") if gitlink else ("100644", "src/file.py")
    def git_read(args, *a, **kw):
        reads.append(args)
        files = f"{mode} {'d' * 40} 0\t{name}\0" if "--stage" in args else f"{name}\0"
        return SimpleNamespace(stdout=files if args[0] == "ls-files" else "s", returncode=1 if args[0] == "merge-base" else 0)
    monkeypatch.setattr(spawn, "room", lambda: 1)
    monkeypatch.setattr(review.session_sync, "refresh_drift_flags", lambda *args: None)
    monkeypatch.setattr(review.session_sync, "refresh_idle_sessions", lambda *args: None)
    monkeypatch.setattr(git, "run", git_read)
    monkeypatch.setattr(git, "dirty_files", lambda *a, **kw: reads.append("dirty") or (
        [] if tracked.read_text() == "original" else ["src/file.py"]))
    monkeypatch.setattr(git, "base_ref", lambda *a: "main")
    monkeypatch.setattr(git, "has_pr_changes", lambda *a: True)
    monkeypatch.setattr(routes_actions, "prepare_pr", lambda *a: None)
    watch = review.ReadinessWatch()
    watch.sweep(db)
    reads.clear()
    watch.sweep(db)
    if not gitlink:
        assert reads == []
    # A size change stays visible when both writes have the same timestamp.
    tracked.write_text("unstaged edit")
    watch.sweep(db)
    assert watch.ready == {"s": False}
    tracked.write_text("original")
    # GitHub's look is held: first pending, then failed (unknown, not "none"), and only then "none open".
    monkeypatch.setattr(review._pr_pool, "submit", lambda *a: SimpleNamespace(done=lambda: False))
    review._head_cache.clear()
    # The cache uses the stored checkout path, which can differ in drive-letter case on Windows.
    key = ("a" * 40, db.get_workspace("w").path)
    assert watch.sweep(db) == ["s"]
    assert bus.tail(db, kinds=("session.pr_ready",)) == []     # not announced on a guess
    review._head_cache[key] = (time.monotonic(), None)
    watch.sweep(db)
    assert bus.tail(db, kinds=("session.pr_ready",)) == []
    if outcome == "open":
        # The previous lookup missed. Its refresh completes during the readiness check.
        review._head_flights.remove(key)
        review._head_cache[key] = (time.monotonic() - review.PR_NONE_TTL - 1, [])
        monkeypatch.setattr(workspaces, "open_pull_requests_at_head",
                            lambda *args: [{"url": "https://github.com/o/r/pull/8", "number": 8}])
        monkeypatch.setattr(review._pr_pool, "submit", lambda fn, *args: fn(*args) or SimpleNamespace(done=lambda: True))
    else:
        if outcome == "none":
            db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES ('s', 's', 'https://github.com/o/r/pull/7', 0)")
        review._head_cache[key] = (time.monotonic(), [])
    watch.sweep(db)
    said = [e["agent_id"] for e in bus.tail(db, kinds=("session.pr_ready",))]
    assert said == ([] if outcome == "open" else ["s"])   # said once the look answered "none", never for an open PR
    reads.clear()
    monkeypatch.setattr(spawn, "room", lambda: 0)
    monkeypatch.setattr(review, "_merge_polled", {})
    watch.sweep(db)
    assert reads == [] and watch.ready == {"s": True} and review._merge_polled == {}


@pytest.mark.parametrize("recorded, expected", [
    pytest.param(False, None, marks=pytest.mark.variant("review finding: a missing gh read as confirmed absence, so no PR")),
    pytest.param(True, True, marks=pytest.mark.variant("review finding: a missing gh dropped the PR already recorded")),
])
def test_missing_gh_is_not_confirmed_absence(db, monkeypatch, recorded, expected, real_github_lookups):
    from types import SimpleNamespace
    from brindle import status_cache, workspaces
    from brindle.daemon import session_review as review
    monkeypatch.setattr(review, "session", lambda db, root: (None, SimpleNamespace(path="/p", branch="b", base_branch=None)))
    monkeypatch.setattr(status_cache, "read_head", lambda path: "h")
    monkeypatch.setattr(workspaces.shutil, "which", lambda *a: None)
    monkeypatch.setattr(review._pr_pool, "submit", lambda fn, *a: fn(*a) or SimpleNamespace(done=lambda: True))
    review._head_cache.clear()
    if recorded:
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES ('s', 'b', 'https://x/pull/1', 0)")
    assert review._pr_open_state(db, "s") is expected    # not "none open": nothing was asked of GitHub


def _readiness_slow_gh_is_parallel_and_bounded(db, monkeypatch, caplog):
    from concurrent.futures import Future
    from contextvars import Context
    from types import SimpleNamespace
    from brindle import spawn, workspaces
    from brindle.daemon import session_review as review
    _open_readiness_prs(db, 2)
    started, scheduled, results = [], [], []
    def submit(check, *args):
        future = Future()
        future.set_running_or_notify_cancel()
        scheduled.append((future, check, args))
        return future
    def end_round(pending, **kwargs):
        # All reads must be submitted before waiting. Keep their futures running
        # across sweeps, without depending on shared threads or wall-clock time.
        assert len(pending) == 2 and all(f.running() for f in pending)
        if not started:
            for _, check, args in scheduled:
                # Executor threads start without the caller's deadline context.
                results.append(Context().run(check, *args))
    # Only the merged-PR polling is under test: the checks refresh has its own pool.
    monkeypatch.setattr(review, "refresh_pr_states", lambda db: None)
    monkeypatch.setattr(review, "_merge_pool", SimpleNamespace(submit=submit))
    monkeypatch.setattr(review, "_merge_checks", {})
    monkeypatch.setattr(review, "_merge_order", {})
    monkeypatch.setattr(review, "wait", end_round)
    # Other sweep steps touch the fake /repo outside the merge-check deadline.
    # In particular, fetch notices resolve its git directory through spawn.read.
    monkeypatch.setattr(review.session_sync, "refresh_drift_flags", lambda *a, **kw: None)
    monkeypatch.setattr(review.session_sync, "refresh_idle_sessions", lambda *a, **kw: None)
    monkeypatch.setattr(review.session_sync, "tell_refused_fetches", lambda db: None)
    def slow(*args, **kwargs):
        assert spawn.current() is not None
        started.append(args)
        raise spawn.Busy("read stopped")
    monkeypatch.setattr(workspaces.github_prs, "read", slow)
    monkeypatch.setattr(workspaces.github_prs, "available", lambda cwd: True)
    monkeypatch.setattr(spawn, "room", lambda: 2)
    monkeypatch.setattr(review, "_merge_polled", {})
    review.ReadinessWatch().sweep(db)
    assert len(started) == 2
    monkeypatch.setattr(review, "_merge_polled", {})
    review.ReadinessWatch().sweep(db)
    assert len(scheduled) == len(started) == 2
    # Finish every controlled read before patches and log capture end.
    for (future, _, _), result in zip(scheduled, results, strict=True):
        future.set_result(result)
    for future in review._merge_checks.values():
        assert future.result() is None
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.variant("a race from a real incident: the pool thread read gh with no slot (main CI run 42855607818)")
def test_slow_gh_read_has_its_slot(monkeypatch):
    """The checks refresh reads on a pool thread, which copies no context: the
    read still runs under a deadline (a slot), never with none."""
    from brindle import spawn, workspaces
    from brindle.daemon import session_review as review
    url = "https://github.com/o/r/pull/9"
    seen = []
    monkeypatch.setattr(review, "_pr_cache", {})
    monkeypatch.setattr(workspaces, "pull_request_checks", lambda *a: seen.append(spawn.current()))
    review._pr_pool.submit(review._read_pr_state, url, "/repo").result()
    assert seen and seen[0] is not None


def test_a_background_pr_lookup_never_outlives_its_test(db, tmp_path, monkeypatch):
    """The Inbox's and goal's look for a PR on a session's HEAD runs on a pool,
    past the read that asked. In a test it must not ask the machine's gh: that
    read GitHub over the network, outlived the test and left reads counted in
    spawn.running() for the next one (the flaky test_spawn rows)."""
    import os
    from brindle import spawn
    from brindle.daemon import session_review as review
    asked = tmp_path / "gh-asked"
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(f"#!/bin/sh\ntouch {asked}\nexec tail -f /dev/null\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{gh.parent}:{os.environ['PATH']}")
    flights, submit = [], review._pr_pool.submit
    monkeypatch.setattr(review._pr_pool, "submit", lambda fn, *args: flights.append(submit(fn, *args)) or flights[-1])
    key = ("a" * 40, str(tmp_path))
    review.open_pr_for_head(db, *key, "root")
    flights[0].result()     # on the base, the hanging gh until its read's deadline stops it
    assert not asked.exists() and spawn.running() == 0


@pytest.mark.variant("regression: a no-PR answer cached for 90 s hid a just-opened PR; failed on base")
def test_a_stale_no_pr_answer_is_asked_again_soon_so_a_new_pr_is_announced(db, monkeypatch):
    """A supervisor's `gh pr create` right after a read of "no PR on this HEAD":
    the old 90 s belief in that none kept the PR's Inbox card (and its
    notification) back for up to 90 s. A found PR is still believed that long."""
    from concurrent.futures import Future
    from brindle import workspaces
    from brindle.daemon import session_review as review
    clock = [1000.0]
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])
    pr = {"url": "https://github.com/o/r/pull/500", "number": 500, "title": "t", "headRefName": "x"}
    looked = []

    def run_now(fn, key):
        looked.append(key)
        fn(key)
        done = Future()
        done.set_result(None)
        return done

    monkeypatch.setattr(review._pr_pool, "submit", run_now)
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda sha, cwd: [pr])
    review._head_cache.clear()
    review._head_flights.clear()
    review._head_changed.clear()
    none_key, found_key = ("a" * 40, "/none"), ("b" * 40, "/found")
    review._head_cache[none_key] = (clock[0], [])          # read: no PR yet
    review._head_cache[found_key] = (clock[0], [pr])
    clock[0] += 11                                         # between a short and a 90 s belief
    review.open_pr_for_head(db, *none_key, "root1")
    review.open_pr_for_head(db, *found_key, "root2")
    assert looked == [none_key]                            # only the "none" is asked again
    assert review._head_cache[none_key][1] == [pr]         # the new PR is found
    assert review._head_changed == {none_key}              # and announced to the Inbox
    review._head_changed.clear()


def _readiness_deferred_prs_get_a_turn(db, monkeypatch, queued):
    from concurrent.futures import Future
    from brindle import spawn, workspaces
    from brindle.daemon import session_review as review
    _open_readiness_prs(db, 5)
    seen, scheduled = [], []
    def submit(check, url, cwd):
        future = Future()
        if len(scheduled) < 4:
            future.set_running_or_notify_cancel()
            check(url, cwd)
        scheduled.append((future, lambda: check(url, cwd)))
        return future
    def end_round(futures, **kw):
        spawn.current().at = 0  # queued work can be dequeued after the round's window
        for future, run in scheduled:
            if future.running():
                future.set_result(False)
            elif queued == "expired":
                future.set_running_or_notify_cancel()
                future.set_result(run())
            else:
                future.cancel()
        scheduled.clear()
    def read(argv, **kw):
        if spawn.current().left() <= 0:
            raise spawn.Busy("deadline passed before gh started")
        seen.append(argv[3])
        return workspaces.subprocess.CompletedProcess(argv, 0, "OPEN", "")
    monkeypatch.setattr(workspaces.github_prs, "read", read)
    monkeypatch.setattr(workspaces.github_prs, "available", lambda cwd: True)
    monkeypatch.setattr(review._merge_pool, "submit", submit)
    monkeypatch.setattr(review, "wait", end_round)
    monkeypatch.setattr(review, "_merge_checks", {})
    monkeypatch.setattr(review, "_merge_order", {})
    for _ in range(2):
        monkeypatch.setattr(review, "_merge_polled", {})
        review.poll_merged(db)
    assert {url.rsplit("/", 1)[1] for url in seen} == {str(n) for n in range(5)}


def _merge_poll_soon_after_boot(db, monkeypatch):
    """A daemon that has never polled this database's PRs polls on its first
    round, even when the clock (time since boot, on Linux) is younger than
    MERGE_POLL_SECONDS: a fresh CI VM skipped it (run 44135119625)."""
    import time
    from concurrent.futures import Future
    from types import SimpleNamespace
    from brindle.daemon import session_review as review
    _open_readiness_prs(db, 1)
    asked = []
    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: 30.0, time=time.time))
    monkeypatch.setattr(review._merge_pool, "submit", lambda check, url, cwd: asked.append(url) or Future())
    monkeypatch.setattr(review, "wait", lambda *a, **kw: None)
    monkeypatch.setattr(review, "_merge_checks", {})
    monkeypatch.setattr(review, "_merge_order", {})
    review.poll_merged(db)
    assert asked == ["https://github.com/o/r/pull/0"]


@pytest.mark.parametrize("broken", [
    pytest.param("@2\t%2", id="short-row",
                 marks=pytest.mark.variant("A two-field row crashes the parser before it can read pane_dead")),
    pytest.param("@1\t%1\t\t\t\ts\t\t1\n", id="missing-liveness",
                 marks=pytest.mark.variant("An empty pane_dead field falsely reports a live session as gone")),
    pytest.param("\t%1\t1\t0\t\ts\t\t1\n", id="missing-window-id",
                 marks=pytest.mark.variant("A full-width row without its window is believed about its pane")),
    pytest.param("@1\t\t0\t\t\ts\t\t1\n", id="missing-pane-id",
                 marks=pytest.mark.variant("A full-width row without its pane leaves a live session unlisted, so gone")),
    pytest.param("1\t%1\t1\t0\t\ts\t\t1\n", id="malformed-window-id",
                 marks=pytest.mark.variant("A window id that isn't one is no better than a missing one")),
    pytest.param("@1\t%1x\t0\t\t\ts\t\t1\n", id="malformed-pane-id",
                 marks=pytest.mark.variant("Text after a pane id lists another pane, so the live session is gone")),
    pytest.param("@1\t%\uff11\t0\t\t\ts\t\t1\n", id="non-ascii-pane-id",
                 marks=pytest.mark.variant("A digit that isn't 0-9 passes as a number but names no pane of tmux's")),
    pytest.param("@\uff11\t%1\t1\t0\t\ts\t\t1\n", id="non-ascii-window-id",
                 marks=pytest.mark.variant("The window id is matched on its own, so it can take such a digit alone")),
])
def test_plan_update_survives_incomplete_pane_listing(db, monkeypatch, broken):
    from types import SimpleNamespace

    from brindle import tmux
    from brindle.daemon.events import Feed, LIVENESS_SECONDS
    from brindle.db import Agent, Workspace

    db.add_workspace(Workspace("w", "/repo", "root", "root", "main", "main", "/repo", None, "root", 0))
    db.add_agent(Agent("s", "w", "supervisor", "codex", None, "interactive", "idle", "%1", None, 0))
    listing = "@1\t%1\t0\t\t\ts\t\t1\n"
    monkeypatch.setattr(tmux, "_tmux", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=listing))
    feed = Feed(db, panes=tmux.list_panes, git_status=lambda *a, **kw: {})
    assert any(m.get("agents") == {"s": True} for m in feed.tick(0))

    bus.publish(db, "visual.plan_changed", repo_root="/repo", root_id="s", visual="v", rev=2)
    listing = broken
    messages = feed.tick(LIVENESS_SECONDS)
    assert any(m.get("kind") == "visual.plan_changed" for m in messages)
    assert not any(m["type"] == "liveness" for m in messages)

    listing = "@1\t%1\t1\t0\t\ts\t\t2\n"
    assert any(m.get("agents") == {"s": False} for m in feed.tick(2 * LIVENESS_SECONDS))


@pytest.mark.variant("The app must hear that recording changed even when no agent did")
def test_liveness_reports_recording_changes_without_agent_changes(db, monkeypatch):
    from brindle import debuglog
    from brindle.daemon.events import Feed, LIVENESS_SECONDS

    recording = False
    monkeypatch.setattr(debuglog, "enabled", lambda: recording)
    feed = Feed(db, panes=list)
    assert feed.tick(0) == [{"type": "liveness", "agents": {}, "debug_enabled": False}]

    recording = True
    assert feed.tick(LIVENESS_SECONDS) == [
        {"type": "liveness", "agents": {}, "gone": [], "debug_enabled": True},
    ]
    assert not feed.tick(2 * LIVENESS_SECONDS)


def test_liveness_reports_recording_off_when_settings_are_malformed(db, monkeypatch):
    from brindle import active_ping, config
    from brindle.daemon.events import Feed, LIVENESS_SECONDS

    monkeypatch.setattr(active_ping, "debug_account", lambda: (True, True))
    feed = Feed(db, panes=list)
    assert feed.tick(0)[0]["debug_enabled"] is True

    settings = config.user_config_path()
    settings.write_text("{", encoding="utf-8")
    assert feed.tick(LIVENESS_SECONDS) == [
        {"type": "liveness", "agents": {}, "gone": [], "debug_enabled": False},
    ]

    settings.write_text("{}", encoding="utf-8")
    assert feed.tick(2 * LIVENESS_SECONDS)[0]["debug_enabled"] is True


def _session_changed_tracks_head_and_index_without_status_changes(db, tmp_path, memory):
    from brindle import git
    from brindle.daemon.events import Feed
    from brindle.db import Agent, DB, Workspace

    if memory:
        db = DB(":memory:")
    private = tmp_path / ".git"
    private.mkdir()
    head = private / "HEAD"
    head.write_text("a" * 40)
    index = private / "index"
    index.write_bytes(b"index")
    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))
    db.add_agent(Agent("s", "w", "supervisor", "claude", None, "interactive", "paused", "", None, 0))
    feed = Feed(db, panes=lambda: [], git_status=lambda *_: git.Status("s", "main", 1, 0, [], 0))
    other_db = db if memory else DB(db.path)
    other = Feed(other_db, panes=lambda: [], git_status=lambda *_: git.Status("s", "main", 1, 0, [], 0))
    feed.tick(0)
    other.tick(0)
    assert not bus.tail(db, kinds=("session.changed",))
    for n, update in enumerate((lambda: head.write_text("b" * 40), lambda: index.write_bytes(b"new index"), index.unlink), 1):
        update()
        first = feed.tick(n * 5)
        second = other.tick(n * 5)
        events = [m for m in first + feed.tick(n * 5 + 1) if m.get("kind") == "session.changed"]
        received = [m for m in second + other.tick(n * 5 + 1) if m.get("kind") == "session.changed"]
        assert len(events) == len(received) == 1
        assert events == received
        assert events[0]["root_id"] == "s"
        assert events[0]["workspace_id"] == "w"
        assert len(bus.tail(db, kinds=("session.changed",))) == n
        assert not [m for m in feed.tick(n * 5 + 2) if m.get("kind") == "session.changed"]
    other_db.conn.close()


def _status_fingerprint(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from brindle import git, status_cache

    (tmp_path / ".git").mkdir()
    source = tmp_path / "main.py"
    source.write_text("original")
    nested = tmp_path / "src"
    nested.mkdir()
    calls = []
    monkeypatch.setattr(git, "base_ref", lambda *a: "main")
    monkeypatch.setattr(git, "ahead_behind", lambda *a: (0, 0))
    monkeypatch.setattr(git, "run", lambda *a: (calls.append(a), SimpleNamespace(stdout="## main\n"))[1])
    status_cache.clear()
    try:
        status_cache.cached_status(tmp_path, "main", now=0)
        calls.clear()
        for now in (5, 10, 15, 30):
            status_cache.cached_status(tmp_path, "main", now=now)
        assert calls == []
        source.write_text("modified and longer")
        status_cache.cached_status(tmp_path, "main", now=31)
        status_cache.cached_status(tmp_path, "main", now=32)
        assert len(calls) == 1
        (nested / "new.py").write_text("new")
        status_cache.cached_status(tmp_path, "main", now=33)
        assert len(calls) == 2
        status_cache.cached_status(tmp_path, "main", now=1000)
        assert len(calls) == 3
    finally:
        status_cache.clear()


@pytest.mark.parametrize("scenario, params", [
    pytest.param(_readiness_reuses_unchanged_sessions, {"gitlink": False, "outcome": "none"}, id="readiness-reuses",
                 marks=pytest.mark.variant("an unchanged tracked file is not re-read: a sweep runs no git at all")),
    pytest.param(_readiness_reuses_unchanged_sessions, {"gitlink": False, "outcome": "open"}, id="readiness-pr-open",
                 marks=pytest.mark.variant("a lookup completing mid-check with a supervisor's PR must not announce the PR as ready")),
    pytest.param(_readiness_slow_gh_is_parallel_and_bounded, {}, id="readiness-slow-gh"),
    pytest.param(_readiness_deferred_prs_get_a_turn, {"queued": "expired"}, id="readiness-deferred-expired",
                 marks=pytest.mark.variant("a queued check starts after deadline expiry before the sweep can cancel it")),
    pytest.param(_merge_poll_soon_after_boot, {}, id="merge-poll-after-boot",
                 marks=pytest.mark.variant("a first poll within a minute of boot was skipped (CI run 44135119625)")),
    pytest.param(_session_changed_tracks_head_and_index_without_status_changes, {"memory": False},
                 id="session_changed-file-db",
                 marks=pytest.mark.variant("two daemons on one database file each announce a change exactly once")),
    pytest.param(_status_fingerprint, {}, id="status_fingerprint",
                 marks=pytest.mark.variant("a cached git status is reused until a file's size or the tree changes")),
])
def test_readiness_and_status_fingerprint(request, scenario, params):
    run_scenario(request, scenario, params)


@pytest.mark.variant("a wrong first-frame token must close the socket with WS_UNAUTHORIZED")
def test_missing_token_is_rejected(db):
    with TestClient(build_app(TOKEN)) as client, \
            client.websocket_connect("/v1/events") as ws:
        ws.send_text("wrong")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == WS_UNAUTHORIZED


def test_first_frame_deadline_closes_event_socket(db, monkeypatch):
    monkeypatch.setattr(auth, "FIRST_FRAME_TIMEOUT", 0)
    with TestClient(build_app(TOKEN)) as client, \
            client.websocket_connect("/v1/events") as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4408


@pytest.mark.parametrize("since,first", [(1, ["event", "event"])])
def test_since_replays_then_tails(db, since, first):
    for n in range(3):
        bus.publish(db, "note", n=n)
    with TestClient(build_app(TOKEN)) as client, \
            client.websocket_connect(f"/v1/events?since={since}") as ws:
        ws.send_text(TOKEN)
        got = [ws.receive_json() for _ in first]
        assert [m["type"] for m in got] == first
        if since == 1:
            assert [m["payload"]["n"] for m in got] == [1, 2]
            bus.publish(db, "note", n=3)
            live = next(m for m in iter(ws.receive_json, None) if m["type"] == "event")
            assert live["payload"] == {"n": 3}


class _EventClient:
    """Drive the real ASGI ``WS /v1/events`` route with bounded receives."""

    def __init__(self, app, query: bytes = b"since=0") -> None:
        import asyncio

        self._in: asyncio.Queue[dict] = asyncio.Queue()
        self._out: asyncio.Queue[dict] = asyncio.Queue()
        self._closed = False
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "path": "/v1/events",
            "query_string": query,
            "headers": [],
            "scheme": "ws",
            "server": ("test", 80),
            "root_path": "",
            "subprotocols": [],
        }
        self.task = asyncio.create_task(app(scope, self._in.get, self._out.put))
        self._in.put_nowait({"type": "websocket.connect"})
        self._in.put_nowait({"type": "websocket.receive", "text": TOKEN})

    async def recv(self, label: str, limit: float = 5.0) -> dict:
        import asyncio
        import json

        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError(f"did not receive {label} within {limit}s")
            getter = asyncio.create_task(self._out.get())
            try:
                done, _ = await asyncio.wait_for(
                    asyncio.wait({getter, self.task}, return_when=asyncio.FIRST_COMPLETED),
                    remaining,
                )
            except asyncio.TimeoutError:
                getter.cancel()
                await asyncio.gather(getter, return_exceptions=True)
                raise AssertionError(f"did not receive {label} within {limit}s") from None
            if getter in done:
                frame = getter.result()
                if frame["type"] == "websocket.accept":
                    continue
                if frame["type"] == "websocket.send":
                    return json.loads(frame["text"])
                raise AssertionError(f"socket closed ({frame}) while waiting for {label}")
            getter.cancel()
            await asyncio.gather(getter, return_exceptions=True)
            if not self._out.empty():
                frame = self._out.get_nowait()
                if frame["type"] == "websocket.accept":
                    continue
                if frame["type"] == "websocket.send":
                    return json.loads(frame["text"])
            exc = self.task.exception() if not self.task.cancelled() else None
            if exc is not None:
                raise exc
            raise AssertionError(f"event route exited while waiting for {label}")

    async def next_matching(self, predicate, label: str, limit: float = 5.0) -> tuple[dict, list[dict]]:
        import asyncio

        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        seen: list[dict] = []
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError(f"did not receive {label} within {limit}s; seen={seen}")
            try:
                msg = await self.recv(label, remaining)
            except AssertionError as err:
                raise AssertionError(f"{err}; seen={seen}") from None
            seen.append(msg)
            if predicate(msg):
                return msg, seen

    async def close(self, limit: float = 5.0, *, force: bool = False) -> None:
        import asyncio

        if not self._closed:
            self._closed = True
            self._in.put_nowait({"type": "websocket.disconnect", "code": 1000})
        if self.task.done():
            await self.task
            return
        try:
            await asyncio.wait_for(asyncio.shield(self.task), limit)
        except asyncio.TimeoutError:
            if force:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            raise AssertionError(f"event route did not shut down within {limit}s") from None


def _signal_async(loop, event) -> None:
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


async def _wait_flag(event, label: str, limit: float = 5.0) -> None:
    import asyncio

    try:
        await asyncio.wait_for(event.wait(), limit)
    except asyncio.TimeoutError:
        raise AssertionError(f"did not observe {label} within {limit}s") from None


@pytest.mark.variant("a held git read must not stall live events or a disconnect: same lines, another order")
def test_events_flow_during_git_sweep(db, tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    import threading
    from brindle import git, status_cache, tmux
    from brindle.daemon import events as events_mod
    from brindle.db import Workspace

    private = tmp_path / ".git"
    private.mkdir()
    (private / "HEAD").write_text("a" * 40)
    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))

    release = threading.Event()
    in_sweep = False
    sweep_calls = 0
    sweep_threads: list[int] = []
    opened: dict[object, int] = {}
    closed: dict[object, int] = {}
    connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            closed[self] = threading.get_ident()
            super().close()

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **{**kwargs, "factory": TrackedConnection})
        opened[conn] = threading.get_ident()
        return conn

    monkeypatch.setattr(events_mod, "TAIL_SECONDS", 0.02)
    monkeypatch.setattr(tmux, "shared_panes", lambda *a, **kw: tmux.PaneSnapshot(tmux.current_server()))
    monkeypatch.setattr(sqlite3, "connect", tracked_connect)

    async def main():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        def slow_git(path, base):
            nonlocal in_sweep, sweep_calls
            sweep_calls += 1
            sweep_threads.append(threading.get_ident())
            in_sweep = True
            _signal_async(loop, entered)
            try:
                release.wait()
            finally:
                in_sweep = False
            return git.Status("s", "main", 1, 0, [], 0)

        monkeypatch.setattr(status_cache, "cached_any_status", slow_git)
        app = build_app(TOKEN)
        ws1 = _EventClient(app)
        ws2 = None
        try:
            first1 = await ws1.recv("ws1 replay")
            assert first1["type"] == "event" and first1["kind"] == "workspace.created"
            await _wait_flag(entered, "git sweep start")

            ws2 = _EventClient(app)
            first2 = await ws2.recv("ws2 replay")
            assert first2["type"] == "event" and first2["kind"] == "workspace.created"

            bus.publish(db, "visual.read", visual_id="v1")
            ev1, seen1 = await ws1.next_matching(
                lambda m: m["type"] == "event" and m["kind"] == "visual.read",
                "visual.read on ws1 while git sweep is held",
            )
            assert ev1["payload"] == {"visual_id": "v1"}
            assert in_sweep and not release.is_set()
            assert not any(m["type"] == "git" for m in seen1)

            ev2, seen2 = await ws2.next_matching(
                lambda m: m["type"] == "event" and m["kind"] == "visual.read",
                "visual.read on ws2 while git sweep is held",
            )
            assert ev2["payload"] == {"visual_id": "v1"}
            assert in_sweep and not release.is_set()
            assert sweep_calls == 1
            assert not any(m["type"] == "git" for m in seen2)

            # Disconnect the first client mid-sweep: shutdown must not hang.
            await ws1.close()
            assert in_sweep and not release.is_set()

            release.set()
            git_msg, _ = await ws2.next_matching(
                lambda m: m["type"] == "git" and m["workspace_id"] == "w",
                "git status on ws2 after sweep release",
            )
            assert git_msg["status"]["ahead"] == 1
            await ws2.close()
        finally:
            release.set()
            clients = [c for c in (ws1, ws2) if c is not None]
            await asyncio.gather(*(c.close(force=True) for c in clients), return_exceptions=True)

    asyncio.run(main())

    assert sweep_calls == 1
    assert opened and set(opened) == set(closed)
    assert all(opened[c] == closed[c] for c in opened)
    assert sweep_threads[0] in opened.values()
    assert len(set(opened.values())) >= 3


def _join_git_sweeps() -> None:
    import threading

    for thread in threading.enumerate():
        if thread.name == "brindle-git-sweep":
            thread.join(5)
            assert not thread.is_alive(), "a git sweep never finished"


def test_git_sweep_error_recovers_and_publishes_session_changed(db, tmp_path, monkeypatch):
    from brindle import git, status_cache
    from brindle.daemon.events import Feed, GIT_SECONDS
    from brindle.db import Agent, Workspace

    private = tmp_path / ".git"
    private.mkdir()
    head = private / "HEAD"
    head.write_text("a" * 40)
    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))
    db.add_agent(Agent("s", "w", "supervisor", "claude", None, "interactive", "paused", "", None, 0))
    now = 0.0
    feed = Feed(db, panes=list, git_status=lambda *_: git.Status("s", "main", 1, 0, [], 0),
                background_git=True, clock=lambda: now)

    def sweep():
        """One due sweep, run to its end, then what the next tick tells the client."""
        nonlocal now
        now += GIT_SECONDS
        feed.tick(now)
        _join_git_sweeps()
        return feed.tick(now)

    def broken(path):
        raise ValueError("boom")

    with monkeypatch.context() as failing:
        failing.setattr(status_cache, "upstream_ref_names", broken)
        assert not [m for m in sweep() if m["type"] == "git"]
    assert [m["workspace_id"] for m in sweep() if m["type"] == "git"] == ["w"]
    head.write_text("b" * 40)
    changed = [m for m in sweep() if m.get("kind") == "session.changed"]
    assert [(m["root_id"], m["workspace_id"]) for m in changed] == [("s", "w")]


@pytest.mark.variant("one slow checkout held back another's count until it was older than the client's: same lines, another order")
def test_each_git_count_goes_out_once_read_and_never_from_the_sweep_before(db, tmp_path):
    import threading
    from brindle import git
    from brindle.daemon.events import Feed, GIT_SECONDS
    from brindle.db import Workspace

    for name in ("w1", "w2"):
        (tmp_path / name).mkdir()
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main", str(tmp_path / name), None, name, 0))
    held, release, read = threading.Event(), threading.Event(), []

    def status(path, base):
        read.append(path)
        if len(read) == 4:      # the second sweep's second checkout
            held.set()
            release.wait(5)     # bounded: a sweep run inline fails below instead of hanging here
        return git.Status("s", "main", 1 if len(read) < 3 else 2, 0, [], 0)

    def counts(feed, now):
        return [m["status"]["ahead"] for m in feed.tick(now) if m["type"] == "git"]

    feed = Feed(db, panes=list, git_status=status, background_git=True)
    feed.tick(0.0)
    _join_git_sweeps()
    assert counts(feed, 0.0) == [1, 1]
    try:
        feed.tick(GIT_SECONDS)
        assert held.wait(5), "the second sweep never reached its second checkout"
        assert counts(feed, GIT_SECONDS) == [2]
        assert counts(Feed(db, panes=list, git_status=status, background_git=True), GIT_SECONDS) == [2]
    finally:
        release.set()
    _join_git_sweeps()
    assert counts(feed, GIT_SECONDS) == [2]


@pytest.mark.variant("an event committed between the feed's two reads was skipped for good: same lines, another order")
def test_a_filtered_feed_keeps_an_event_published_while_it_reads(db, monkeypatch):
    from brindle.daemon.events import Feed

    feed = Feed(db, repo_root="/repo", panes=list)
    real = bus.tail

    def tail(*args, **kwargs):
        rows = real(*args, **kwargs)
        monkeypatch.setattr(bus, "tail", real)
        bus.publish(db, "session.changed", repo_root="/repo", root_id="s")
        return rows

    monkeypatch.setattr(bus, "tail", tail)
    assert [e["kind"] for e in feed.events() + feed.events()] == ["session.changed"]
