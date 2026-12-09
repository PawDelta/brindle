"""Supervisor chats whose terminal is gone must not stay in the sidebar
forever. They used to: a supervisor only gets paused by the wrapper around
its own CLI (agents._pause_when_done -> agents.ended), which never runs when
tmux itself goes away (a reboot, `tmux kill-server`), so the row stayed
"idle"; paused sessions were never hidden; and after a tmux restart the new
server hands out the same pane ids (%1 again), so an old supervisor's pane
could even look alive."""

import time

import pytest

from brindle import agents, tmux, view, workspaces
from brindle.db import Agent

LONG_AGO = 3600.0


@pytest.fixture
def root(db, repo):
    ws = workspaces.adopt_root(db, str(repo))
    yield ws
    tmux.kill_session(ws.tmux_session)


def add(db, ws, agent_id, *, mode="interactive", status="idle", window="", parent=None,
        age=0.0, profile="supervisor"):
    t = time.time() - age
    a = Agent(agent_id, ws.id, profile, "claude", parent, mode, status, window, None, t,
              status_since=t)
    db.add_agent(a)
    return a


def running_window(ws):
    tmux.ensure_session(ws.tmux_session, ws.path, {})
    return tmux.new_window(ws.tmux_session, "agent", ws.path, ["sleep", "300"], {})


def shown(db, repo):
    return {a["id"]: a for ws in view.snapshot(db, str(repo)) for a in ws["agents"]}


def test_a_paused_supervisor_with_nothing_running_is_hidden_but_resumable(db, repo, root):
    add(db, root, "p1", status="paused", window="%99999", age=LONG_AGO)
    assert "p1" not in shown(db, repo)
    assert agents.latest_paused(db, root).id == "p1"


def test_a_reused_pane_id_only_counts_for_the_newest_agent(db, repo, root, record_property):
    pane = running_window(root)
    add(db, root, "stale", window=pane, age=LONG_AGO)
    add(db, root, "current", window=pane)
    # The listing's raw answer goes in the results (once, on psmux, it listed nothing here).
    try:
        panes = tmux.list_panes()
    except tmux.PanesUnknown as e:
        record_property("pane_listing", e.outcome)
        raise
    # With each pane's verdict and exit: once the pane was listed and still not counted as running.
    record_property("pane_listing", {**(panes.outcome or {}), "pane": str(pane), "listed": sorted(panes),
                                     "alive": {k: bool(v) for k, v in sorted(panes.items())},
                                     "exits": {k: list(v) for k, v in sorted(panes.exits.items())}})
    alive = view.live_agents(db, panes)
    assert "current" in alive and "stale" not in alive
    got = shown(db, repo)
    assert "current" in got and "stale" not in got


# -- hooks must reach the agent that launched them ------------------------------
#
# Claude Code can run a session in a process its background daemon started for
# an earlier launch, so the environment its hooks inherit (BRINDLE_AGENT_ID) can
# name an older supervisor: that one was then marked busy and nudged with its
# old autopilot goal, while the real session looked idle.


@pytest.mark.parametrize("explicit_agent", [
    pytest.param(True, marks=pytest.mark.variant("A hook's explicit agent ID must override the stale environment inherited from Claude's daemon")),
    False,
])
def test_the_hook_command_wins_over_a_stale_environment(db, repo, root, monkeypatch, explicit_agent):
    from typer.testing import CliRunner

    from brindle.cli import app

    add(db, root, "old", status="idle", age=LONG_AGO)
    add(db, root, "new", status="idle")
    if not explicit_agent:
        db.update_agent("new", session_ref="s-new")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "old")  # what the daemon's process carries
    res = CliRunner().invoke(app, ["_hook", "prompt-submit"] + (["--agent", "new"] if explicit_agent else []),
                             input='{"session_id": "s-new", "prompt": "hi"}')
    assert res.exit_code == 0, res.output
    assert db.get_agent("new").status == "processing"
    assert db.get_agent("new").session_ref == "s-new"
    assert db.get_agent("old").status == "idle" and db.get_agent("old").session_ref is None

