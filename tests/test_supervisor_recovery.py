"""Behavior required of the supervisor recovery operations behind the MCP tools."""

import json
from dataclasses import replace

import pytest

from brindle import inbox, mcp_server, plans, tasks, visual_offers, wake
from brindle.approval_sources import PERSON_IN_APP
from brindle.supervisor_recovery import complete_plan_card, recover_plan_delivery, resolve_orphan_assignment
from test_plans import PLAN, session  # noqa: F401 - fixture


def test_direct_plan_card(db, session):
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError

    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "schema", "title": "Schema", "test": "python -m pytest tests/test_schema.py"},
    ]).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    summary = "Added the presets schema."
    complete_plan_card(pid, "schema", 1, summary)
    complete_plan_card(pid, "schema", 1, summary)
    with pytest.raises(ToolError):
        complete_plan_card(pid, "schema", 1, "Different work")
    assert plans.direct_completions(db, pid) == {"schema": summary}
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert not started
    [card] = plans._board(db, plans.get(db, pid))
    assert (card["state"], card["test_state"]) == ("merged", "not run")
    plans.start_draft(db, pid, author="supervisor")
    plans.decide(db, pid, plans.get(db, pid)["rev"], True, approval=PERSON_IN_APP, then_build=True)
    with pytest.raises(ToolError):
        complete_plan_card(pid, "schema", 1, summary)
    assert plans._board(db, plans.get(db, pid))[0]["state"] == "queued"
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert started
    with pytest.raises(ToolError):
        complete_plan_card(pid, "schema", 2, summary)
    assert not plans.direct_completions(db, pid)


@pytest.mark.xfail(strict=True, raises=ModuleNotFoundError, reason="orphan_assignments pending")
def test_orphan_assignment(db, session):
    boss, _ = session
    ws = db.get_workspace(boss.workspace_id)
    task = tasks.enqueue(db, boss, ws, "developer", "Build UI", "assign", isolate=True, branch=None,
                         done_when=None, files=["ui.py"], depends_on=["task:gone", "task:schema"])
    db.add_task(replace(task, id="gone", caller_id="former", caller_ws_id="removed", depends_on=None))
    db.add_task(replace(task, id="schema", files=None, depends_on=None))
    tasks.note_cross_wait(db, task.id, "task:gone")
    resolve_orphan_assignment(task.id, "gone")
    remaining = db.get_task(task.id)
    assert remaining.state == "pending" and json.loads(remaining.depends_on) == ["task:schema"]


@pytest.mark.xfail(strict=True, raises=ModuleNotFoundError, reason="plan_recovery pending")
def test_recover_plan_delivery(db, session, monkeypatch):
    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Org presets")
    assert db.open_plan_offer(boss.id, "Org presets", plans.OFFER_OPEN + "offer")
    plans.answer_offer(db, boss.id, "offer", False)  # Headless delivery leaves the decision pending.
    [decision] = db.conn.execute("SELECT id, body FROM inbox WHERE agent_id=?", (boss.id,))
    unrelated = db.enqueue(boss.id, "Another update", None)
    db.update_agent(boss.id, headless=0)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(inbox, "usable", lambda agent: True)
    sent = []

    def deliver(agent, text, sender):
        sent.append(text)
        return True

    monkeypatch.setattr(inbox, "send", deliver)
    recover_plan_delivery()
    recover_plan_delivery()
    assert sent == [decision["body"]]
    assert db.message_delivered(decision["id"]) and not db.message_delivered(unrelated)
