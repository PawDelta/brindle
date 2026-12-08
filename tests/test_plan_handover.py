"""A session's plan goes with it on handover (brindle.sessions.handover_to):
the new supervisor revises and withdraws it, and a live supervisor with a
plan of its own keeps that one rather than having two."""

import time

from brindle import agents, plans, sessions, visual_offers, visuals
from brindle.db import Agent, Workspace
from test_plans import PLAN, session  # noqa: F401 - fixture


def _dest(db, tmp_path) -> Workspace:
    """Another checkout of the session's repo, to hand the session to."""
    ws = Workspace("ws2", str(tmp_path / "integration"), "integration", "integration", "main", None, str(tmp_path),
                   None, "brindle-ws2", time.time())
    db.add_workspace(ws)
    return ws


def _supervisor(db, ws, aid) -> Agent:
    a = Agent(aid, ws.id, "supervisor", "claude", None, "interactive", "idle", "%2", None, time.time(), headless=1)
    db.add_agent(a)
    return a


def _hand_over(db, monkeypatch, dest, live=None):
    """Hand session ``boss`` to ``dest``: to ``live`` if it is the supervisor up
    there, else to a supervisor started for it (``new``)."""
    monkeypatch.setattr(agents, "spawn", lambda db_, ws, profile, **kw: _supervisor(db_, ws, "new"))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: live is not None and a.id == live)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    monkeypatch.setattr(agents, "send_message", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "pause", lambda db_, rid, **kw: None)
    return sessions.handover_to(db, "boss", dest, "carry on")


def _asked(db, root) -> None:
    visual_offers.person_spoke(db, root, "Make a planning doc.")


def test_after_handover_the_new_supervisor_can_revise_the_plan(db, session, tmp_path, monkeypatch):
    boss, _ = session
    _asked(db, boss)
    pid = plans.propose(db, boss, PLAN)["id"]
    h = _hand_over(db, monkeypatch, _dest(db, tmp_path))

    new = h.agent
    assert plans.open_plan(db, new.id)["id"] == pid and plans.open_plan(db, "boss") is None
    revised = plans.propose(db, new, PLAN + "\n\nAnd a third worker.", plan_id=pid)
    assert revised["rev"] == 2 and revised["root_id"] == new.id
    # Its earlier revision's page still opens in the reader.
    assert visuals.page(db, pid, "1").is_file()
    assert plans.cancel(db, pid, None, person=False, caller=new)["state"] == "cancelled"


def test_a_live_supervisor_with_its_own_plan_keeps_it_and_a_new_one_takes_the_session(db, session, tmp_path,
                                                                                      monkeypatch):
    boss, _ = session
    _asked(db, boss)
    pid = plans.propose(db, boss, PLAN)["id"]
    dest = _dest(db, tmp_path)
    there = _supervisor(db, dest, "there")
    _asked(db, there)
    theirs = plans.propose(db, there, PLAN)["id"]

    h = _hand_over(db, monkeypatch, dest, live="there")

    # Taking the session over would give "there" two open plans: a new supervisor takes it instead.
    assert h.agent.id == "new" and "plan" in h.why
    assert plans.open_plan(db, "there")["id"] == theirs and plans.open_plan(db, "new")["id"] == pid
