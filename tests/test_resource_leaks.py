"""Finished work must not leave processes or tmux sessions behind."""
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

from brindle import agents, codex_hook, pidctl, tmux, workspaces
from brindle.db import Agent, Workspace


def gone(pid):
    if not pidctl.exists(pid):     # not os.kill(pid, 0): on Windows that ends the process
        return True
    if pidctl.WINDOWS:     # no zombies there: a pid that exists runs
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return out.strip().startswith("Z")


def test_an_app_server_that_never_answers_is_gone_with_its_children(tmp_path, monkeypatch):
    """The hook trust step gave up on a silent ``codex app-server`` but killed
    only the process it started, leaving whatever that spawned running."""
    pidfile = tmp_path / "child.pid"
    fake = tmp_path / "codex"
    fake.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import os, subprocess, sys, threading
        wait = "import threading; threading.Event().wait()"
        child = subprocess.Popen([sys.executable, "-c", wait])
        with open({str(pidfile) + ".tmp"!r}, "w") as f:
            f.write(str(child.pid))
        os.replace({str(pidfile) + ".tmp"!r}, {str(pidfile)!r})   # published whole, at once
        print("starting up", flush=True)   # not an answer
        threading.Event().wait()
    """))
    fake.chmod(0o755)
    if sys.platform == "win32":     # Windows starts a program by its extension, never by a #! line
        launcher = tmp_path / "codex.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake}" %*\n')
        fake = launcher
    # Its wait for an answer runs out once the child's pid is published (the
    # line printed after it wakes the wait), not after the real seconds: the
    # file only ever exists complete, so the pid read below is whole. Should it
    # already be there when the wait starts, the wait just runs its seconds.
    monkeypatch.setattr(codex_hook, "time",
                        SimpleNamespace(monotonic=lambda: 1e9 if pidfile.exists() else 0.0))

    with pytest.raises(codex_hook.CodexHookError, match="didn't answer"):
        codex_hook._AppServer(str(fake), [], 3.0)

    child = int(pidfile.read_text())
    deadline = time.monotonic() + 10
    while not gone(child) and time.monotonic() < deadline:
        time.monotonic()
    assert gone(child)


def test_closing_the_reviewer_of_a_removed_workspace_ends_its_session(db, repo):
    """The pipeline removes a merged workspace but keeps the session its
    reviewer runs in; closing the reviewer then left the session behind."""
    session = "brindle_proj_feat-done"
    ws = Workspace("proj/feat-done", str(repo), "feat-done", "worktree", "feat-done", "main",
                   str(repo / "gone"), None, session, time.time())
    db.add_workspace(ws)
    tmux.ensure_session(session, str(repo), {})
    pane = tmux._tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:",
                      "cat").stdout.strip()
    db.add_agent(Agent("r1", ws.id, profile="reviewer", provider="claude", parent_id=None,
                       mode="review", status="done", tmux_window=pane, result="ok",
                       created_at=time.time()))

    workspaces.remove(db, ws, keep_session=True)
    assert tmux.has_session(session)
    agents._closing_session("r1").write_text(session)   # as finish_review notes it
    agents.close_removed(db, "r1")

    assert not tmux.has_session(session)


def test_sidebar_survives_closing_the_reviewer_of_a_removed_workspace(db, monkeypatch):
    """The sidebar had followed the person into the merged workspace's session;
    ending that session must not take the sidebar with it, though the merge
    that removed the workspace took the reviewer's record (its root link) too."""
    from brindle import pipeline

    for ws_id, session in (("rootws", "root_s"), ("workerws", "worker_s")):
        db.add_workspace(Workspace(ws_id, "/repo", ws_id, "worktree", ws_id, "main", f"/{ws_id}",
                                   None, session, time.time()))
    db.add_agent(Agent("root1", "rootws", "supervisor", "claude", None, "interactive", "idle",
                       "%root", None, time.time()))
    db.add_agent(Agent("r1", "workerws", "reviewer", "claude", "root1", "review", "done",
                       "%review", None, time.time()))
    db.set_sidebar_pane("root1", "%sidebar")
    db.add_review("workerws", "sha", "r1", True, "ok")
    monkeypatch.setattr(pipeline, "on_review",   # the approval merges: the workspace is removed
                        lambda db, caller, ws, approved, summary: db.delete_workspace(ws.id) or True)
    monkeypatch.setattr(agents, "report_result", lambda *a, **k: None)
    monkeypatch.setattr(agents, "close_later", lambda agent_id: None)
    agents.finish_review(db, "r1", "workerws")
    assert db.get_agent("r1") is None
    where = {"%sidebar": "worker_s"}
    events = []
    monkeypatch.setattr(agents, "kill", lambda db, agent_id: None)
    monkeypatch.setattr(agents.tmux, "pane_session", where.get)
    monkeypatch.setattr(agents.tmux, "session_attached", lambda session: session == "root_s")
    monkeypatch.setattr(agents, "bring_sidebar",
                        lambda db, root_id, session: where.update({"%sidebar": session}))
    monkeypatch.setattr(agents.tmux, "kill_session",
                        lambda session: events.append((session, where["%sidebar"])))

    agents.close_removed(db, "r1")

    assert events == [("worker_s", "root_s")]
