"""The daemon and the sidebars stay quiet while nothing changes: a checkout
whose git status can't be read isn't asked again every sweep, and a session
root runs one sidebar, never two."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import bus
from brindle.db import Agent, Workspace


@pytest.mark.variant("Adding finished tasks exposes a full scan even when the queue returns the same task.")
def test_daemon_idle_cpu_queue_poll_skips_finished_tasks(db):
    from brindle import tasks

    def add(state, count):
        db.conn.executemany(
            "INSERT INTO tasks(id, repo_root, caller_ws_id, profile, task_text, mode, isolate, state, created_at)"
            " VALUES (?, '/repo', 'w', 'dev', '', 'assign', 1, ?, 0)",
            ((f"{state}-{i}", state) for i in range(count)))

    def poll():
        steps = 0

        def count():
            nonlocal steps
            steps += 1
            return 0

        db.conn.set_progress_handler(count, 1)
        try:
            assert [task.id for task in tasks.queued(db)] == ["pending-0"]
        finally:
            db.conn.set_progress_handler(None, 0)
        return steps

    add("pending", 1)
    before = poll()
    add("merged", 256)
    assert poll() < 2 * before


@pytest.mark.variant("Repeated opens expose redundant chmods even when the final permissions are correct.")
def test_daemon_idle_cpu_db_open_avoids_redundant_permission_writes(tmp_path, monkeypatch):
    import os
    import stat

    from brindle.db import DB

    if os.name != "posix":
        pytest.skip("POSIX file modes")
    path = tmp_path / "daemon.db"
    first = DB(str(path))
    writes = 0
    chmod = os.chmod

    def record(target, mode):
        nonlocal writes
        writes += 1
        chmod(target, mode)

    try:
        path.chmod(0o644)
        monkeypatch.setattr(os, "chmod", record)
        for _ in range(3):
            DB(str(path)).conn.close()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert writes == 1
    finally:
        first.conn.close()


@pytest.mark.variant("Polling status and readiness together detects duplicate reads of the same packed refs.")
def test_daemon_idle_cpu_packed_refs_read_once_per_revision(tmp_path, monkeypatch):
    from brindle import status_cache
    from brindle.daemon import session_review

    own = tmp_path / ".git"
    own.mkdir()
    (own / "HEAD").write_text("ref: refs/heads/session\n")
    packed = own / "packed-refs"
    ws = Workspace("w", str(tmp_path), "s", "worktree", "session", "main", str(tmp_path), None, "s", 0)
    reads = 0
    read_text = Path.read_text

    def counted(path, *args, **kwargs):
        nonlocal reads
        if path == packed:
            reads += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    for version, sha in enumerate(("a" * 40, "b" * 40), start=1):
        replacement = own / "new-refs"
        replacement.write_text(f"{sha} refs/heads/session\n{sha} refs/remotes/origin/main\n")
        replacement.replace(packed)
        for _ in range(3):
            assert status_cache.read_head(tmp_path) == sha
            fp = session_review._fingerprint(ws, "main")
            assert fp is not None and (fp.head, fp.origin) == (sha, sha)
        assert reads == version


def test_a_failing_status_backs_off_instead_of_running_git_every_sweep(db, tmp_path):
    """The owner's daemon sat at 75% CPU: 24 workspaces in benchmark repos the
    OS had half cleaned up (a .git with no HEAD) failed their status on every
    5 s sweep, for every app client, each failure a fork of the whole daemon."""
    from brindle import git
    from brindle.daemon.events import GIT_SECONDS, Feed

    gutted = tmp_path / "bench" / "repo"
    (gutted / ".git").mkdir(parents=True)
    db.add_workspace(Workspace("w", str(gutted), "repo", "repo", "s", None, str(gutted), None, "s", 0))
    looks = []

    def status(path, base):
        looks.append(path)
        if not (gutted / ".git" / "HEAD").exists():
            raise git.GitError("git status: fatal: not a git repository")
        return git.Status("s", None, 0, 0, [], None)

    # Two app windows: each has its own feed, both on the one database.
    feeds = [Feed(db, panes=lambda: [], git_status=status) for _ in range(2)]
    sweeps = range(0, 600, int(GIT_SECONDS))
    for now in sweeps:
        for feed in feeds:
            feed.tick(now)
    assert 1 < len(looks) < 10, f"{len(looks)} looks in {len(sweeps) * len(feeds)} sweeps"

    # Repaired (the repo made again): looked at on the next sweep, not after the wait.
    (gutted / ".git" / "HEAD").write_text("ref: refs/heads/s\n")
    before = len(looks)
    told = feeds[0].tick(600)
    assert len(looks) == before + 1
    assert [m["workspace_id"] for m in told if m["type"] == "git"] == ["w"]
    assert not bus.tail(db, kinds=("session.changed",))


def test_a_second_sidebar_for_a_session_does_not_start_while_one_runs(db, tmp_path, monkeypatch):
    """One `brindle watch --sidebar` per session root: a second (a launch that
    found tmux too slow to say the first was there) closes at once, and the
    root's sidebar row points at the one still running. A tmux that can't say
    whose sidebar a pane is never lets one run unguarded."""
    import os

    from brindle import agents, tmux, watch

    db.add_workspace(Workspace("w", "/repo", "s", "worktree", "s", "main", str(tmp_path), None, "s", 0))
    db.add_agent(Agent("root", "w", "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    monkeypatch.setattr(watch, "_log_to_file", lambda: None)
    monkeypatch.setattr("brindle.spawn.exit_on_hangup", lambda: None)
    monkeypatch.delenv("BRINDLE_SIDEBAR_ROOT", raising=False)
    started, second = [], []

    def dashboard(*a):
        """The first sidebar's screen: while it shows, the launch starts a second pane."""
        started.append(os.environ["TMUX_PANE"])
        if len(started) == 1:
            monkeypatch.setenv("TMUX_PANE", "%2")
            second.append(watch.run("/repo", sidebar=True))

    def tmux_down(*a):
        raise tmux.TmuxError("tmux: timed out")

    # All this needs of curses is the wrapper that would draw: a stand-in, so it runs where
    # Python has no curses (Windows) as it does elsewhere.
    monkeypatch.setattr(watch, "curses", SimpleNamespace(wrapper=dashboard))
    # The sidebar runs on tmux's dialect (psmux's turns it off), which names its pane from TMUX_PANE.
    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())
    tag = {"%1": "root", "%2": "root"}
    for launcher_says_root, tmux_up in ((False, True), (True, False)):
        started.clear(), second.clear()
        db.set_sidebar_pane("root", "%2")           # the launch recorded the second pane
        if launcher_says_root:
            monkeypatch.setenv("BRINDLE_SIDEBAR_ROOT", "root")
        monkeypatch.setattr(agents, "sidebar_root", (lambda pane: tag[pane]) if tmux_up else tmux_down)
        monkeypatch.setattr(tmux, "get_pane_tag", (lambda pane, key: tag[pane]) if tmux_up else tmux_down)
        monkeypatch.setenv("TMUX_PANE", "%1")
        first = watch.run("/repo", sidebar=True)
        assert started == ["%1"], "a second sidebar started while the first ran"
        assert (first, second) == (True, [False])
        assert db.get_sidebar_pane("root") == ("%1" if tmux_up else "%2")

    # No root from the launcher and none from tmux: it doesn't start at all.
    monkeypatch.delenv("BRINDLE_SIDEBAR_ROOT")
    started.clear()
    with pytest.raises(tmux.TmuxError):
        watch.run("/repo", sidebar=True)
    assert started == []
