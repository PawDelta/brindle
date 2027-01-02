import os
from collections import Counter
from pathlib import Path

import pytest

from brindle import debuglog, git, tmux
from brindle.daemon import routes_actions, session_review
from brindle.daemon import events
from brindle.daemon.events import Feed, GIT_SECONDS, LIVENESS_SECONDS
from brindle.db import Agent, DB, Workspace


@pytest.mark.variant("linked checkouts spell one packed-refs file's path differently")
def test_packed_refs_are_read_once_across_linked_gitdir_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(git, "_PACKED", {})
    private = tmp_path / "worktrees" / "linked"
    private.mkdir(parents=True)
    packed = tmp_path / "packed-refs"
    packed.write_text(f"{'a' * 40} refs/heads/main\n")
    reads = 0
    read_text = Path.read_text

    def counted(path, *args, **kwargs):
        nonlocal reads
        if path.name == "packed-refs":
            reads += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    assert git.packed_refs(tmp_path) == git.packed_refs(private / "../..")
    assert reads == 1
    replacement = tmp_path / "packed-refs.lock"
    replacement.write_text(f"{'b' * 40} refs/heads/main\n")
    replacement.replace(packed)
    assert git.packed_refs(private / "../..")["refs/heads/main"] == "b" * 40
    assert git.packed_refs(tmp_path)["refs/heads/main"] == "b" * 40
    assert reads == 2
    assert len(git._PACKED) == 1


@pytest.mark.variant("Exercises both a queued finished review and a later sweep after its pane becomes live")
def test_git_sweep_skips_finished_private_reviews_and_rechecks_on_restart(tmp_path, monkeypatch):
    db = DB(":memory:")
    key = "repo/pr-review-" + "1" * 32
    sha = "a" * 40
    tree = tmp_path / "brindle-pr-review-case" / "tree"
    db.add_workspace(Workspace(key, str(tmp_path), key.split("/")[1], "main", "HEAD", sha,
                               str(tree), None, key, 0))
    db.add_agent(Agent("reviewer", key, "reviewer", "claude", None, "review", "done", "", "approved", 0,
                       review_sha=sha))
    db.add_review(key, sha, "reviewer", True, "approved")
    markers = []

    def marker(*args):
        markers.append(args)
        return None

    monkeypatch.setattr(events, "_checkout_marker", marker)

    def status(path, base):
        return git.Status(None, base, 0, 0, [], None)

    feed = Feed(db, git_status=status)
    assert feed._git_sweep(0) == []
    # A batch already queued before the reviewer finished also skips it.
    events._sweep_git(feed._changes, db, 0, status, {}, tmux.PaneSnapshot(), [key])
    assert not markers
    assert key not in feed._changes.git

    db.update_agent("reviewer", tmux_window="%1")
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes["%1"] = True
    feed._last_panes = panes
    updates = feed._git_sweep(GIT_SECONDS)
    assert len(markers) == 1
    assert [update["workspace_id"] for update in updates] == [key]

    db.update_agent("reviewer", tmux_window="", result=None)
    feed._git_sweep(2 * GIT_SECONDS)
    assert len(markers) == 2


@pytest.mark.variant("Staggered clients share one database read per interval while keeping their repo filters")
def test_clients_share_liveness_read_and_keep_repo_filters(monkeypatch, tmp_path):
    db = DB(":memory:")
    repos = [str(tmp_path / name) for name in ("first", "second")]
    for repo in repos:
        db.add_workspace(Workspace(repo, repo, "root", "root", "main", "main", repo, None, "root", 0))
        db.add_agent(Agent(repo, repo, "supervisor", "codex", None, "interactive", "idle", "", None, 0))
    reads = Counter()
    for name in ("list_agents", "list_live_agents"):
        original = getattr(db, name)

        def counted(*, name=name, original=original):
            reads[name] += 1
            return original()

        monkeypatch.setattr(db, name, counted)
    unknown = False

    def panes():
        if unknown:
            raise tmux.PanesUnknown("listing unavailable", {})
        return []

    monkeypatch.setattr(tmux, "shared_panes", panes)
    monkeypatch.setattr(debuglog, "enabled", lambda: False)
    monkeypatch.setattr(Feed, "_git_sweep", lambda *_: [])
    feeds = [Feed(db), *(Feed(db, repo_root=repo) for repo in repos), Feed(db)]
    for feed in feeds:
        feed.events()
    for index, (feed, expected) in enumerate(zip(feeds, (repos, repos[:1], repos[1:], repos))):
        update, = feed.tick(0 if index == 0 else 0.5)
        assert set(update["agents"]) == set(expected)
    assert reads == {"list_live_agents": 1}

    db.set_status(repos[0], "done")
    unknown = True
    for feed in feeds:
        assert not any(update["type"] == "liveness" for update in feed.tick(LIVENESS_SECONDS))

    unknown = False
    for index, feed in enumerate(feeds):
        updates = feed.tick(2 * LIVENESS_SECONDS)
        if index == 2:
            assert updates == []
        else:
            assert updates[0]["gone"] == repos[:1]
    assert reads == {"list_live_agents": 2}

    db.add_agent(Agent("hung", repos[1], "worker", "codex", None, "interactive", "idle", "%1", None, 0,
                       tmux_server="hung"))

    def hangs(*_args, **_kwargs):
        raise tmux.TmuxTimeout("that server doesn't answer")

    monkeypatch.setattr(tmux, "window_alive", hangs)
    assert feeds[1].tick(3 * LIVENESS_SECONDS) == []


@pytest.mark.variant("each idle sweep once reread a finished checkout's Git pointers and history; other tests cover its lines, not its reads")
def test_finished_checkout_sweep_reuses_status_until_branch_moves(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git.run(["init", "-b", "main"], repo)
    git.run(["-c", "user.name=Test", "-c", "user.email=test@example.com",
             "commit", "--allow-empty", "-m", "base"], repo)
    checkout = tmp_path / "checkout"
    git.run(["worktree", "add", "-b", "worker", str(checkout)], repo)
    db = DB(":memory:")
    db.add_workspace(Workspace("ws", str(repo), "worker", "worktree", "worker", "main",
                               str(checkout), None, "worker", 0))
    db.add_agent(Agent("root", "ws", "lead", "codex", None, "interactive", "done", "", None, 0))
    calls = Counter()
    list_agents = db.list_agents

    def historical_rows():
        calls["history"] += 1
        return list_agents()

    def status(path, base):
        calls["git"] += 1
        return git.status(path, base)

    read_text = Path.read_text

    def read_pointer(path, *args, **kwargs):
        if path.name in {".git", "commondir"}:
            calls["pointer"] += 1
        return read_text(path, *args, **kwargs)

    stat_path = Path.stat

    def stat_pointer(path, *args, **kwargs):
        if path == checkout / ".git":
            calls["pointer_stat"] += 1
        return stat_path(path, *args, **kwargs)

    monkeypatch.setattr(db, "list_agents", historical_rows)
    monkeypatch.setattr(Path, "read_text", read_pointer)
    monkeypatch.setattr(Path, "stat", stat_pointer)
    feed = Feed(db, git_status=status)
    assert feed._git_sweep(0)[0]["status"]["ahead"] == 0
    calls.pop("pointer", None)
    calls.pop("pointer_stat", None)
    assert feed._git_sweep(GIT_SECONDS) == []
    assert calls.pop("pointer_stat", 0) <= 1
    assert calls == {"git": 1}

    git.run(["-c", "user.name=Test", "-c", "user.email=test@example.com",
             "commit", "--allow-empty", "-m", "work"], checkout)
    assert feed._git_sweep(2 * GIT_SECONDS)[0]["status"]["ahead"] == 1
    assert calls["git"] == 2 and calls["history"] == 0


@pytest.mark.variant("Two goals on one checkout each see an edit made below its root, even mid-sweep")
def test_readiness_reads_each_goals_agents_once_and_detects_nested_edit(monkeypatch, tmp_path):
    git.run(["init", "-b", "main"], tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    tracked = nested / "tracked"
    tracked.write_text("base\n")
    git.run(["add", "."], tmp_path)
    git.run(["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base"], tmp_path)
    git.run(["switch", "-c", "worker"], tmp_path)
    repo = str(tmp_path)
    db = DB(":memory:")
    db.add_workspace(Workspace("ws", repo, "worker", "worktree", "worker", "main", repo, None, "worker", 0))
    db.add_agent(Agent("root", "ws", "lead", "codex", None, "interactive", "done", "", None, 0))
    for number in range(5):
        db.add_agent(Agent(f"worker-{number}", "ws", "worker", "codex", "root", "assign", "done", "", None, number))
    db.add_autopilot("root")
    db.update_autopilot("root", state="done")
    db.add_agent(Agent("second", "ws", "lead", "codex", None, "interactive", "done", "", None, 0))
    db.add_autopilot("second")
    db.update_autopilot("second", state="done")
    db.add_agent(Agent("pending", "ws", "lead", "codex", None, "interactive", "idle", "", None, 0))
    db.add_agent(Agent("pending-worker", "ws", "worker", "codex", "pending", "assign", "idle", "", None, 0))
    db.add_autopilot("pending")
    monkeypatch.setattr(session_review.spawn, "room", lambda: 1)
    monkeypatch.setattr(session_review, "poll_merged", lambda _: None)
    monkeypatch.setattr(session_review, "refresh_pr_states", lambda _: None)
    monkeypatch.setattr(routes_actions, "land_phase_prs", lambda _: None)
    monkeypatch.setattr(routes_actions, "prepare_pr", lambda *_: None)
    monkeypatch.setattr(session_review, "reasons",
                        lambda *_a, **_kw: git.dirty_files(repo, tracked_only=True))
    watch = session_review.ReadinessWatch()
    loaded = set()
    agent_rows = watch._agent_rows

    def record_loaded(*args):
        tree = agent_rows(*args)
        loaded.update(row["id"] for row in tree)
        return tree

    monkeypatch.setattr(watch, "_agent_rows", record_loaded)
    watch.sweep(db, sync_pending=False)
    assert watch.ready == {"root": True, "second": True, "pending": False}
    assert loaded == {"root", "second", *(f"worker-{number}" for number in range(5))}
    watch.sweep(db, sync_pending=False)

    statements = []
    stats = []
    lstat = os.lstat

    def count_tracked(path, *args, **kwargs):
        if Path(path) == tracked:
            stats.append(path)
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", count_tracked)
    db.conn.set_trace_callback(statements.append)
    watch.sweep(db, sync_pending=False)
    db.conn.set_trace_callback(None)
    assert sum("FROM agents" in sql or "JOIN agents" in sql for sql in statements) < 5
    assert len(stats) == 2

    def edited_while_judging(*_args, **_kwargs):
        dirty = git.dirty_files(repo, tracked_only=True)
        tracked.write_text("changed below the checkout root\n")
        return dirty

    db.set_status("worker-0", "idle")
    monkeypatch.setattr(session_review, "reasons", edited_while_judging)
    watch.sweep(db, sync_pending=False)
    assert watch.ready == {"root": True, "second": False, "pending": False}

    watch.sweep(db, sync_pending=False)
    assert watch.ready == {"root": False, "second": False, "pending": False}
