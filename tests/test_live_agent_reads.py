"""Reads of the agents table that a poll makes must not grow with every agent ever run."""
import pytest

from brindle import cull, tmux
from brindle.daemon import lifecycle
from brindle.db import DB, Agent


def _agent(name: str, status: str, created_at: float) -> Agent:
    return Agent(id=name, workspace_id="w", profile="p", provider="claude", parent_id=None, mode="assign",
                 status=status, tmux_window="", result=None, created_at=created_at)


def test_the_idle_check_loads_only_agents_that_are_not_finished(monkeypatch):
    db = DB(":memory:")
    db.conn.execute("PRAGMA foreign_keys=OFF")
    for a in (_agent("late", "idle", 3.0), _agent("gone", "done", 2.0), _agent("early", "paused", 1.0)):
        db.add_agent(a)
    assert [a.id for a in db.list_agents()] == ["early", "gone", "late"]
    assert [a.id for a in db.list_live_agents()] == ["early", "late"]

    monkeypatch.setattr(DB, "reader", classmethod(lambda cls: db))
    monkeypatch.setattr(db, "done", lambda: None, raising=False)
    monkeypatch.setattr("brindle.tmux.list_panes", lambda: {})
    monkeypatch.setattr(db, "list_agents", lambda *a: (_ for _ in ()).throw(AssertionError("read every agent")))
    assert lifecycle._agents_running() is False     # an error there reads as "still running"


@pytest.mark.variant("each phase once loaded every finished agent; other tests cover its lines, not its reads")
def test_the_cleanup_sweeps_status_phases_never_read_finished_agents(monkeypatch):
    """Each once read every agent ever run, every minute, two of them one query at a time."""
    db = DB(":memory:")
    db.conn.execute("PRAGMA foreign_keys=OFF")
    db.add_agent(_agent("gone", "done", 1.0))
    get = db.get_agent
    monkeypatch.setattr(db, "list_agents", lambda *a: (_ for _ in ()).throw(AssertionError("read every agent")))
    monkeypatch.setattr(db, "get_agent", lambda i: get(i) if i != "gone" else (_ for _ in ()).throw(
        AssertionError("read a finished agent")))
    panes = tmux.PaneSnapshot()
    cull.decline_environment_setups(db, panes)
    cull.read_kept_screens(db, panes)
    cull.read_busy_screens(db, panes)
    for phase in (cull.note_dead_panes, cull.note_stuck, cull.note_goal_loops, cull.note_idle_unreported,
                  cull.note_unreported_commits, cull.note_long_commands, cull.note_silent, cull.note_api_errors,
                  cull.note_model_refused):
        phase(db, 1e9, panes)
