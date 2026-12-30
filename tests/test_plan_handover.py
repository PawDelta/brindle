"""A session's plan goes with it on handover (brindle.sessions.handover_to):
the new supervisor revises and withdraws it, and a live supervisor with a
plan of its own keeps that one rather than having two."""

import asyncio
import time

import pytest

from brindle import agents, autopilot, mcp_server, plans, sessions, tasks, visual_offers, visuals
from brindle.db import PERSON_SENDER, Agent, Workspace
from test_plans import PLAN, session  # noqa: F401 - fixture
from plan_drafts import waiting_draft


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
    def spawn(db_, ws, profile, **kw):
        a = _supervisor(db_, ws, "new")
        db_.add_autopilot(a.id)
        return a

    monkeypatch.setattr(agents, "spawn", spawn)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: live is not None and a.id == live)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    monkeypatch.setattr(agents, "send_message", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "pause", lambda db_, rid, **kw: None)
    return sessions.handover_to(db, "boss", dest, "carry on")


def _asked(db, root) -> None:
    visual_offers.person_spoke(db, root, "Make a planning doc.")


def test_requeue_after_handover_leaves_cancelled_plan_history_in_place(db, session, tmp_path, monkeypatch):
    boss, _ = session
    _asked(db, boss)
    pid = plans.propose(db, boss, PLAN, split=[{"id": "schema", "title": "Schema", "test": "true"}], plan_id=waiting_draft(db))["id"]
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    [old] = db.list_tasks()
    plans.cancel(db, pid, 1, person=True)
    dest = _dest(db, tmp_path)
    new = _hand_over(db, monkeypatch, dest).agent
    assert tasks._cancel(db, old.id, "given up")
    tasks.requeue(db, new, dest, old.id)
    [replacement] = [t for t in db.list_tasks() if t.id != old.id]
    assert replacement.caller_id == new.id
    assert plans.card_task_link(db, pid, "schema")["task_id"] == old.id


@pytest.mark.parametrize("declined", [
    pytest.param(False, marks=pytest.mark.variant(
        "the plan answered the offer (planned): the main path, whose offer value differs from a decline's")),
    pytest.param(True, marks=pytest.mark.variant(
        "the person said no to planning first, then asked for a plan: the offer stays dismissed, not planned")),
])
def test_after_handover_the_new_supervisor_can_revise_the_plan(db, session, tmp_path, monkeypatch, declined):
    boss, _ = session
    # A goal big enough to be offered a plan first: the plan below answers that offer.
    db.add_autopilot("boss")
    autopilot.set_goal(db, "boss", "Org presets", [(f"step {i}", "true", None) for i in range(5)])
    if declined:
        plans.answer_offer(db, "boss", plans.open_offer_id(db.get_autopilot("boss").plan_offer), False)
    _asked(db, boss)
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    answer = db.get_autopilot("boss").plan_offer
    # Old plan mail predates plan_messages. Current mail has an explicit link,
    # even when its body does not name the plan.
    legacy = db.enqueue(boss.id, f"An older plan notice mentioning {pid}.", None)
    unrelated = db.enqueue(boss.id, "An unrelated worker summary.", None)
    person_chat = db.enqueue(boss.id, f"The person approved plan {pid} (r1). Check that later.", PERSON_SENDER)
    with db.tx() as c:
        linked = db.enqueue(boss.id, "A decision about the rollout.", PERSON_SENDER)
        c.execute("INSERT INTO plan_messages VALUES (?,?)", (linked, pid))
        notice = plans._queue_message(c, boss.id, "A plan notice without an ID in its body.", plan_id=pid)
        delivered = plans._queue_message(c, boss.id, "Already read.", plan_id=pid)
        db.mark_delivered(delivered)
    h = _hand_over(db, monkeypatch, _dest(db, tmp_path))

    new = h.agent
    mail = {row["id"]: (row["agent_id"], row["sender_id"]) for row in db.conn.execute(
        "SELECT id, agent_id, sender_id FROM inbox")}
    assert mail[legacy] == mail[notice] == (new.id, None)
    assert mail[linked] == (new.id, PERSON_SENDER)
    assert mail[unrelated] == mail[delivered] == (boss.id, None)
    assert mail[person_chat] == (boss.id, PERSON_SENDER)
    assert plans.open_plan(db, new.id)["id"] == pid and plans.open_plan(db, "boss") is None
    # The person's answer comes across: no fresh offer asks again, or holds the new session's work.
    assert db.get_autopilot(new.id).plan_offer == answer
    revised = plans.propose(db, new, PLAN + "\n\nAnd a third worker.", plan_id=pid)
    assert revised["rev"] == 2 and revised["root_id"] == new.id
    # Its earlier revision's page still opens in the reader.
    assert visuals.page(db, pid, "1").is_file()
    assert plans.cancel(db, pid, None, person=False, caller=new)["state"] == "cancelled"


@pytest.mark.parametrize("their_plan", [
    "open",
    pytest.param("approved", marks=pytest.mark.variant(
        "an approved plan is history, not a clash: the live supervisor still takes the session over")),
])
def test_a_live_supervisor_takes_the_session_over_unless_both_have_an_open_plan(
        db, session, tmp_path, monkeypatch, their_plan):
    boss, _ = session
    _asked(db, boss)
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    dest = _dest(db, tmp_path)
    there = _supervisor(db, dest, "there")
    _asked(db, there)
    theirs = plans.propose(db, there, PLAN, plan_id=waiting_draft(db))["id"]
    if their_plan == "approved":
        with db.tx() as c:
            c.execute("UPDATE plans SET state='approved' WHERE id=?", (theirs,))

    h = _hand_over(db, monkeypatch, dest, live="there")

    if their_plan == "open":
        # Taking the session over would give "there" two open plans: a new supervisor takes it instead.
        assert h.agent.id == "new" and h.why
        assert plans.open_plan(db, "there")["id"] == theirs and plans.open_plan(db, "new")["id"] == pid
    else:
        assert h.agent.id == "there" and h.why is None
        assert plans.open_plan(db, "there")["id"] == pid and set(sessions.live_plans(db, "there")) == {theirs, pid}
