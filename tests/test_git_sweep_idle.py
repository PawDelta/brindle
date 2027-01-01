import os
from types import SimpleNamespace

import pytest

from brindle import bus, git, status_cache
from brindle.daemon import events
from brindle.daemon.events import Feed
from brindle.db import Agent, DB, Workspace


def test_finished_workspaces_defer_status_but_detect_head_changes(db, tmp_path):
    counted = []
    panes = {"live": True}
    common = tmp_path / "common"
    base_ref = common / "refs" / "heads" / "main"
    base_ref.parent.mkdir(parents=True)
    base_ref.write_text("a" * 40)

    def status(path, base):
        name = os.path.basename(path)
        counted.append(name)
        if not os.path.exists(os.path.join(path, ".git")):
            raise FileNotFoundError(path)
        dirty = ["edit.py"] if os.path.exists(os.path.join(path, "edit.py")) else []
        behind = int(base_ref.read_text().startswith("b"))
        return git.Status(name, base, 0, behind, dirty, None)

    for order, name in enumerate(("finished", "resumed", "live")):
        path = tmp_path / name
        path.mkdir()
        private = common / "worktrees" / name
        private.mkdir(parents=True)
        (path / ".git").write_text(f"gitdir: ../common/worktrees/{name}\n")
        (private / "commondir").write_text("../..\n")
        (private / "HEAD").write_text("ref: refs/heads/finished" if name == "finished" else "a" * 40)
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main", str(path), None, name, order))
        db.add_agent(Agent(name, name, "supervisor", "claude", None, "interactive",
                           "idle" if name == "live" else "done", name, None, 0))
    packed = common / "packed-refs"
    packed.write_text(f"{'a' * 40} refs/heads/finished\n")

    feed = Feed(db, panes=lambda: panes, git_status=status)
    assert {msg["workspace_id"] for msg in feed.tick(0) if msg["type"] == "git"} == {
        "finished", "resumed", "live",
    }

    # An amend can change HEAD without changing the status counts.
    counted.clear()
    (common / "worktrees" / "resumed" / "HEAD").write_text("c" * 40)
    assert not [msg for msg in feed.tick(events.GIT_SECONDS) if msg["type"] == "git"]
    assert counted == ["resumed", "live"]
    assert "resumed" in {event["workspace_id"] for event in bus.tail(db, kinds=("session.changed",))}

    counted.clear()
    base_ref.write_text("b" * 40)
    for now in (2 * events.GIT_SECONDS, events.GIT_IDLE_SECONDS, 2 * events.GIT_IDLE_SECONDS):
        feed.tick(now)
    assert counted == ["live"] * 3

    # A newly connected feed still gets the finished rows' last counts.
    other = Feed(db, panes=lambda: panes, git_status=status)
    assert {msg["workspace_id"]: msg["status"]["behind"]
            for msg in other.tick(2 * events.GIT_IDLE_SECONDS) if msg["type"] == "git"} == {
        "finished": 0, "resumed": 0, "live": 1,
    }

    db.update_agent("resumed", status="idle")
    panes["resumed"] = True
    for name in ("finished", "resumed", "live"):
        (tmp_path / name / "edit.py").touch()
    counted.clear()
    messages = feed.tick(2 * events.GIT_IDLE_SECONDS + events.GIT_SECONDS)
    assert counted == ["resumed", "live"]
    assert {msg["workspace_id"]: msg["status"]["dirty_files"] for msg in messages if msg["type"] == "git"} == {
        "resumed": ["edit.py"], "live": ["edit.py"],
    }

    counted.clear()
    messages = feed.tick(events.GIT_FINISHED_SECONDS)
    assert counted == ["finished", "resumed", "live"]
    assert {msg["workspace_id"]: msg["status"]["dirty_files"] for msg in messages if msg["type"] == "git"} == {
        "finished": ["edit.py"],
    }

    dotgit = tmp_path / "finished" / ".git"
    pointer = dotgit.read_text()
    dotgit.unlink()
    feed.tick(events.GIT_FINISHED_SECONDS + events.GIT_SECONDS)
    dotgit.write_text(pointer)
    counted.clear()
    feed.tick(events.GIT_FINISHED_SECONDS + 2 * events.GIT_SECONDS)
    assert counted == ["finished", "resumed", "live"]

    # Another checkout can move a finished one's branch and pack it again: only packed-refs shows it.
    counted.clear()
    packed.write_text(f"{'a' * 40} refs/heads/finished\n{'d' * 40} refs/heads/other\n")
    feed.tick(events.GIT_FINISHED_SECONDS + 3 * events.GIT_SECONDS)
    assert "finished" not in counted
    packed.write_text(f"{'e' * 40} refs/heads/finished\n{'d' * 40} refs/heads/other\n")
    feed.tick(events.GIT_FINISHED_SECONDS + 4 * events.GIT_SECONDS)
    assert "finished" in counted


def test_unchanged_checkout_skips_status_and_head(db, tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    common = tmp_path / "common"
    private = common / "worktrees" / "s"
    private.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: ../common/worktrees/s\n")
    (private / "commondir").write_text("../..\n")
    (private / "HEAD").write_text("ref: refs/heads/s\n")
    branch = common / "refs" / "heads" / "s"
    branch.parent.mkdir(parents=True)
    branch.write_text("a" * 40)
    base = branch.with_name("main")
    base.write_text("b" * 40)
    upstream = common / "refs" / "remotes" / "upstream" / "s"
    upstream.parent.mkdir(parents=True)
    upstream.write_text("c" * 40)
    packed = common / "packed-refs"
    reflog = private / "logs" / "HEAD"
    reflog.parent.mkdir()
    reflog.write_text("existing reflog")
    index = private / "index"
    index.write_bytes(b"index")
    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(checkout), None, "s", 0))
    db.add_agent(Agent("s", "w", "supervisor", "claude", None, "interactive", "idle", "s", None, 0))
    calls = []
    read_head = status_cache.read_head

    def head(path):
        calls.append("head")
        return read_head(path)

    dirty = []

    def status(path, base_branch):
        calls.append("status")
        return status_cache.cached_any_status(path, base_branch)

    def git_status(args, path):
        assert args[0] == "status"
        upstream_oid = upstream.read_text() if upstream.exists() else packed.read_text()
        ahead = {"c": 2, "f": 1, "a": 0}[upstream_oid[0]]
        return SimpleNamespace(stdout=f"## s...upstream/s [ahead {ahead}]\n" + "".join(f" M {p}\n" for p in dirty))

    def ahead_behind(*_):
        return (int(base.read_text().startswith("e")), 1 if branch.read_text().startswith("a") else 2)

    def rewrite(path, value):
        stamp = path.stat()
        path.write_text(value)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))

    monkeypatch.setattr(status_cache, "read_head", head)
    monkeypatch.setattr(status_cache, "_deep_entries", lambda *_: None)
    monkeypatch.setattr(git, "base_ref", lambda *_: "main")
    monkeypatch.setattr(git, "ahead_behind", ahead_behind)
    monkeypatch.setattr(git, "run", git_status)
    # Git status has already reported the upstream by the time the app opens.
    status_cache.cached_any_status(checkout, "main")
    feed = Feed(db, panes=lambda: {"s": False}, git_status=status)
    assert [msg["workspace_id"] for msg in feed.tick(0) if msg["type"] == "git"] == ["w"]
    assert calls == ["status", "head"]
    calls.clear()

    assert not [msg for msg in feed.tick(5) if msg["type"] == "git"]
    assert calls == []

    other_db = DB(db.path)
    try:
        other = Feed(other_db, repo_root="/repo", panes=lambda: {"s": False}, git_status=status)
        assert [msg["workspace_id"] for msg in other.tick(7) if msg["type"] == "git"] == ["w"]
        assert calls == []

        stamp = index.stat()
        os.utime(index, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        dirty = ["staged.py"]
        first = [msg for msg in feed.tick(10) if msg["type"] == "git"]
        second = [msg for msg in other.tick(12) if msg["type"] == "git"]
        assert first == second
        assert [msg["status"]["dirty_files"] for msg in first] == [["staged.py"]]
        assert calls == ["status", "head"]

        # These changes only touch shared refs. This worktree's private files stay put.
        for now, ref, oid, field, expected in (
            (15, base, "e", "behind", 1),
            (20, upstream, "f", "unpushed", 1),
            (25, branch, "d", "ahead", 2),
        ):
            calls.clear()
            rewrite(ref, oid * 40)
            assert [msg["status"][field] for msg in feed.tick(now) if msg["type"] == "git"] == [expected]
            assert calls == ["status", "head"]

        packed.write_text(f"{'f' * 40} refs/remotes/upstream/s\n")
        upstream.unlink()
        assert not [msg for msg in feed.tick(30) if msg["type"] == "git"]
        calls.clear()
        rewrite(packed, f"{'a' * 40} refs/remotes/upstream/s\n")
        assert [msg["status"]["unpushed"] for msg in feed.tick(35) if msg["type"] == "git"] == [0]
        assert calls == ["status", "head"]
    finally:
        other_db.conn.close()


def test_working_tree_edits_are_recounted_sooner_with_a_live_agent(db, tmp_path):
    from brindle import tmux
    from brindle.daemon.events import GIT_IDLE_SECONDS, GIT_SECONDS

    calls = []

    def status(path, base):
        name = os.path.basename(path)
        calls.append(name)
        dirty = ["edited.py"] if os.path.getsize(os.path.join(path, "edited.py")) else []
        return git.Status(name, base, 0, 0, dirty, None)

    for name in ("live", "idle"):
        path = tmp_path / name
        private = path / ".git"
        private.mkdir(parents=True)
        (private / "HEAD").write_text("a" * 40)
        (path / "edited.py").touch()
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main", str(path), None, name, 0))
        db.add_agent(Agent(name, name, "supervisor", "claude", None, "interactive", "idle", name, None, 0))

    feed = Feed(db, panes=lambda: {"live": True, "idle": False}, git_status=status)
    feed.tick(0)
    calls.clear()
    for name in ("live", "idle"):
        (tmp_path / name / "edited.py").write_text("edited")

    messages = feed.tick(GIT_SECONDS)
    assert calls == ["live"]
    assert [(msg["workspace_id"], msg["status"]["dirty_files"])
            for msg in messages if msg["type"] == "git"] == [("live", ["edited.py"])]
    messages = feed.tick(GIT_IDLE_SECONDS)
    assert [(msg["workspace_id"], msg["status"]["dirty_files"])
            for msg in messages if msg["type"] == "git"] == [("idle", ["edited.py"])]

    # A new listener shares the settled git snapshot but has no pane history.
    def unknown():
        raise tmux.PanesUnknown("incomplete listing", {})

    (tmp_path / "live" / "edited.py").write_text("")
    other = Feed(db, panes=unknown, git_status=status)
    messages = other.tick(GIT_IDLE_SECONDS + GIT_SECONDS)
    assert [(msg["workspace_id"], msg["status"]["dirty_files"])
            for msg in messages if msg["type"] == "git" and msg["workspace_id"] == "live"] == [("live", [])]


@pytest.mark.variant("a newly discovered upstream moving during status must get recounted even with an unchanged stat")
def test_upstream_discovered_during_a_ref_update_is_recounted(db, tmp_path, monkeypatch):
    private = tmp_path / ".git"
    upstream = private / "refs" / "remotes" / "origin" / "topic"
    upstream.parent.mkdir(parents=True)
    upstream.write_text("a" * 40)
    base = private / "refs" / "heads" / "main"
    base.parent.mkdir()
    base.write_text("b" * 40)
    (private / "HEAD").write_text("c" * 40)
    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))
    counted = []
    before = upstream.stat()

    def coarse_stat(stat):
        def read(path, *args, **kwargs):
            # Both writes fall in the same filesystem timestamp interval.
            return before if path == upstream else stat(path, *args, **kwargs)
        return read

    def git_status(args, path):
        unpushed = int(upstream.read_text().startswith("a"))
        if not counted:
            # Move the ref while Git's result still reflects the old value.
            upstream.write_text("b" * 40)
        counted.append(unpushed)
        return SimpleNamespace(stdout=f"## topic...origin/topic [ahead {unpushed}]\n")

    monkeypatch.setattr(status_cache, "_deep_entries", lambda *_: None)
    monkeypatch.setattr(os, "stat", coarse_stat(os.stat))
    monkeypatch.setattr(os, "lstat", coarse_stat(os.lstat))
    monkeypatch.setattr(git, "base_ref", lambda *_: "main")
    monkeypatch.setattr(git, "ahead_behind", lambda *_: (0, 0))
    monkeypatch.setattr(git, "run", git_status)
    feed = Feed(db, panes=dict)
    assert [msg["status"]["unpushed"] for msg in feed.tick(0) if msg["type"] == "git"] == [1]
    assert [msg["status"]["unpushed"] for msg in feed.tick(5) if msg["type"] == "git"] == [0]
    assert not [msg for msg in feed.tick(10) if msg["type"] == "git"]
    assert counted == [1, 0]


def test_malformed_checkout_does_not_interrupt_healthy_workspace(db, tmp_path):
    calls = []

    def status(path, base):
        name = os.path.basename(path)
        calls.append(name)
        return git.Status(name, base, 0, 0, [], None)

    for order, (name, head) in enumerate((
        ("nulbyte", "ref: refs/heads/a\0b\n"),     # not "nul": a reserved device name on Windows
        ("invalid", "ref: refs/heads/a..b\n"),
        ("loop", "b" * 40),
        ("healthy", "a" * 40),
    )):
        path = tmp_path / name
        private = path / ".git"
        private.mkdir(parents=True)
        (private / "HEAD").write_text(head)
        if name == "loop":
            (private / "index").symlink_to("index")
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main", str(path), None, name, order))

    feed = Feed(db, panes=dict, git_status=status)
    messages = feed.tick(0)
    assert [msg["workspace_id"] for msg in messages if msg["type"] == "git"] == ["nulbyte", "invalid", "loop", "healthy"]
    calls.clear()
    feed.tick(5)
    assert calls == ["nulbyte", "invalid", "loop"]


@pytest.mark.variant("scans run eight at once cost eight times the CPU; no result or line differs, only the turns")
def test_every_tree_scan_waits_for_its_turn(repo, monkeypatch):
    """Worktrees warmed together are due together, and their scans, all run at once,
    took eight times the CPU. Both the first look and the later safety look take a turn,
    and never hold it while git runs: git may wait for room, and every other scan with it."""
    turns, scans, gits = [], [], []
    walk, run = os.walk, git.run

    class Turn:
        def __enter__(self):
            turns.append(True)

        def __exit__(self, *_):
            turns.pop()

    def scan(*args, **kwargs):
        scans.append(bool(turns))
        return walk(*args, **kwargs)

    def run_git(*args, **kwargs):
        gits.append(bool(turns))
        return run(*args, **kwargs)

    status_cache.clear()
    monkeypatch.setattr(status_cache, "_walking", Turn())
    monkeypatch.setattr(os, "walk", scan)
    monkeypatch.setattr(git, "run", run_git)
    for now in (0, status_cache.TTL):
        status_cache.cached_status(repo, "main", now=now)
    assert scans == [True, True]
    assert gits and not any(gits)
