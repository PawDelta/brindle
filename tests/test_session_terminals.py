"""Closing a session ends the idle terminals of its workspaces (brindle.session_terminals).
The multiplexer and the process table are faked; the DB is real."""

import pytest
from test_reap_stale import OLD, add, fake_tmux, pane, session  # noqa: F401 - fake_tmux is a fixture

from brindle import procs, tmux
from brindle.db import Workspace
from brindle.service import sessions

SHELL_PID = 4242


@pytest.fixture
def kept_worker(db, tmp_path, fake_tmux, monkeypatch):  # noqa: F811 - the imported fixture
    """A session whose worker's workspace is kept (its branch isn't merged),
    its terminal holding only the shell brindle opened for it."""
    main = Workspace("proj/main", str(tmp_path), "main", "main", "main", None, str(tmp_path), None,
                     "brindle_proj_main", OLD)
    feat = Workspace("proj/feat", str(tmp_path), "feat", "worktree", "feat", "main", str(tmp_path / "feat"),
                     None, "brindle_proj_feat", OLD, session_root="boss")
    db.add_workspace(main)
    db.add_workspace(feat)
    add(db, main, "boss", mode="interactive", profile="supervisor")
    add(db, feat, "w1", parent_id="boss", result="did it")
    fake_tmux.sessions = [session(feat.tmux_session, pane("%3", feat.path, pid=SHELL_PID, cmd="zsh"))]
    fake_tmux.table = {SHELL_PID: procs.Proc(SHELL_PID, 1, "-zsh", "-zsh")}
    monkeypatch.setattr(procs, "table", lambda: dict(fake_tmux.table))
    return fake_tmux


def test_closing_a_session_ends_the_idle_terminal_of_its_kept_workspace(db, kept_worker):
    sessions.close_session(db, "boss")

    assert kept_worker.killed == ["brindle_proj_feat"]
    assert db.get_workspace("proj/feat") is not None    # the workspace itself stays


@pytest.mark.parametrize("use", [
    pytest.param("a command running",
                 marks=pytest.mark.variant("a command in front when the close plans, not only on the re-read")),
    "a background job", "a client attached"])
def test_closing_a_session_leaves_an_idle_terminal_in_use(db, kept_worker, use):
    [s] = kept_worker.sessions
    if use == "a command running":
        s.panes[0].command = "python"
        kept_worker.table[4243] = procs.Proc(4243, SHELL_PID, "python serve.py", "python serve.py")
    elif use == "a background job":     # started with `&`: the shell is still in front
        kept_worker.table[4243] = procs.Proc(4243, SHELL_PID, "npm run dev", "npm run dev")
    else:
        s.attached = True

    sessions.close_session(db, "boss")

    assert kept_worker.killed == []


def test_closing_a_session_leaves_an_idle_terminal_that_changed_since_planning(db, kept_worker, monkeypatch):
    [s] = kept_worker.sessions

    def listing(prefix="brindle_", fresh=False):
        if fresh:      # the re-read just before ending it: a command has started in the pane
            s.panes[0].command = "python"
        return kept_worker.sessions
    monkeypatch.setattr(tmux, "session_infos", listing)

    sessions.close_session(db, "boss")

    assert kept_worker.killed == []
    assert db.get_agent("w1").dismissed_at is not None    # the close itself went through
