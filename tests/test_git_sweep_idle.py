import os

from brindle import git, status_cache
from brindle.daemon.events import Feed
from brindle.db import Agent, DB, Workspace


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

    def status(path, base):
        calls.append("status")
        return git.Status("s", base, 1 if branch.read_text().startswith("a") else 2, 0, dirty, None)

    monkeypatch.setattr(status_cache, "read_head", head)
    feed = Feed(db, panes=lambda: {"s": True}, git_status=status)
    assert [msg["workspace_id"] for msg in feed.tick(0) if msg["type"] == "git"] == ["w"]
    assert calls == ["status", "head"]
    calls.clear()

    assert not [msg for msg in feed.tick(5) if msg["type"] == "git"]
    assert calls == []

    other_db = DB(db.path)
    try:
        other = Feed(other_db, repo_root="/repo", panes=lambda: {"s": True}, git_status=status)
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

        # With no HEAD reflog a commit may move only the symbolic HEAD's ref.
        calls.clear()
        stamp = branch.stat()
        branch.write_text("b" * 40)
        os.utime(branch, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        assert [msg["status"]["ahead"] for msg in feed.tick(15) if msg["type"] == "git"] == [2]
        assert calls == ["status", "head"]
    finally:
        other_db.conn.close()


def test_working_tree_edits_are_recounted_sooner_with_a_live_agent(db, tmp_path):
    from brindle.daemon.events import GIT_IDLE_SECONDS, GIT_LIVE_SECONDS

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

    messages = feed.tick(GIT_LIVE_SECONDS)
    assert calls == ["live"]
    assert [(msg["workspace_id"], msg["status"]["dirty_files"])
            for msg in messages if msg["type"] == "git"] == [("live", ["edited.py"])]
    messages = feed.tick(GIT_IDLE_SECONDS)
    assert [(msg["workspace_id"], msg["status"]["dirty_files"])
            for msg in messages if msg["type"] == "git"] == [("idle", ["edited.py"])]
