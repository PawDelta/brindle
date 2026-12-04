"""The person's Stop for a native agent's turn: the daemon's route sends the
pane its Ctrl-C only while a turn runs, and the runner takes one Ctrl-C per
turn as the stop, ignoring the rest."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from brindle import tmux
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.native.runner import Stop

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("status, reused, sent", [
    ("processing", False, True),
    ("idle", False, False),
    # A stale row after a tmux restart: its pane id now belongs to a newer agent, never to be interrupted.
    ("processing", True, False),
])
def test_stop_route_sends_ctrl_c_only_to_a_running_turn_in_its_own_pane(db, monkeypatch, status, reused, sent):
    monkeypatch.setattr(tmux, "current_server", lambda: None)    # before the rows: add_agent records it
    db.add_workspace(Workspace("ws", "/repo", "ws", "worktree", "ws", "main", "/repo", None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", status, "%3", None, 1.0))
    if reused:
        db.add_agent(Agent("n2", "ws", "dev", "native", None, "handoff", "processing", "%3", None, 2.0))
    panes = tmux.PaneSnapshot(None)
    panes["%3"] = True
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **kw: panes)
    keys = []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *k, **kw: keys.append((target, *k)))
    with TestClient(build_app(TOKEN)) as client:
        got = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
    assert got.status_code == 200 and got.json()["stopped"] is sent
    assert keys == ([("%3", "C-c")] if sent else [])


def test_runner_takes_one_ctrl_c_per_turn_and_none_between_turns():
    stop = Stop()
    stop.handle(2, None)                # between turns: ignored
    with stop.turn():
        with pytest.raises(KeyboardInterrupt):
            stop.handle(2, None)        # the Stop
        stop.handle(2, None)            # a second one while the first is taken: ignored
    with stop.turn(), pytest.raises(KeyboardInterrupt):
        stop.handle(2, None)            # the next turn can be stopped again
