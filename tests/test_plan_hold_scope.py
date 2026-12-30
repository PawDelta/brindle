"""What an open planning doc holds (brindle.tasks.plan_holds): only its own
work, tasks linked to its split or to a goal milestone. Other work the
supervisor declares with assign's outside_plan runs at once, alongside the
plan, where the person can stop it. Runs through the real assign, hold and
dispatch code."""

import asyncio
import time

import pytest

from starlette.testclient import TestClient

from brindle import mcp_server, plans, tasks, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from test_plans import AUTH, ONE, PLAN, TOKEN, _shared, library, messages, session  # noqa: F401 - fixtures
from plan_drafts import waiting_draft

SPLIT = [{"id": "schema", "title": "Schema", "test": "uv run pytest tests/test_presets.py -q"}]
HOTFIX = "fix the failing release build"


def _open_plan(db, boss) -> str:
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    return mcp_server.propose_plan(PLAN, split=SPLIT, plan_id=waiting_draft(db)).split()[2]


@pytest.mark.variant("unrelated work held behind an open plan: the owner's reported stall")
def test_unrelated_work_with_a_reason_starts_while_the_plan_is_open(db, session):
    boss, started = session
    pid = _open_plan(db, boss)

    reply = asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))

    assert started == ["bump the release version"] and pid in reply
    [row] = plans.to_dto(db, plans.get(db, pid))["alongside"]
    assert (row["title"], row["reason"], row["state"], row["can_stop"]) == (
        "bump the release version", HOTFIX, "working", True)


@pytest.mark.variant("fast-path work with a reason held behind the open plan by its small-fix goal row")
def test_alongside_work_is_not_held_once_it_gains_a_goal_row(db, session):
    boss, _ = session
    pid = _open_plan(db, boss)
    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))
    [task] = db.list_tasks()

    db.set_task_milestone(task.id, "bump the release version")   # as the fast path does

    assert not tasks.plan_work(db, task, pid)


@pytest.mark.variant("the plan's own task released early alongside unrelated work")
def test_plan_worker_task_stays_held_while_alongside_work_runs(db, session):
    boss, started = session
    pid = _open_plan(db, boss)

    asyncio.run(mcp_server.assign("developer", "build the schema", plan_worker=f"{pid}:schema"))
    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))

    [held] = db.list_tasks(state="pending")
    assert held.task_text == "build the schema" and tasks.plan_holds(db, held)
    assert tasks.sweep(db) == 0 and started == ["bump the release version"]
    # "Holding N tasks" counts only the plan's own work.
    assert plans.holding_count(db, boss.id, pid) == 1
    from brindle.service import inbox
    rows, _ = inbox._visual_items(db, None, set())
    plan_row = next(row for row in rows if row.visual_id == pid)
    assert (plan_row.held_tasks, plan_row.visual_has_choice) == (1, False)
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert started == ["bump the release version", "build the schema"]


@pytest.mark.variant("plan work slipping past the hold with no link and no reason")
def test_an_assign_with_no_link_and_no_reason_is_refused(db, session):
    boss, started = session
    pid = _open_plan(db, boss)

    reply = asyncio.run(mcp_server.assign("developer", "bump the release version"))

    assert reply.startswith("Not started") and "outside_plan" in reply and pid in reply
    assert db.list_tasks() == [] and started == []


@pytest.mark.variant("a dry run promising a start the real assign would refuse or hold")
def test_dry_run_runs_plan_checks(db, session):
    boss, started = session
    pid = _open_plan(db, boss)

    held = asyncio.run(mcp_server.assign("developer", "build the schema", plan_worker=f"{pid}:schema",
                                         dry_run=True))
    refused = asyncio.run(mcp_server.assign("developer", "bump the release version", dry_run=True))

    assert f"queue: would queue behind plan {pid}" in held
    assert "queue: refused:" in refused and "outside_plan" in refused
    assert db.list_tasks() == [] and started == []
    assert plans._board(db, plans.get(db, pid))[0].get("task_id") is None


@pytest.mark.variant("a pending reviewer freezing the whole session, the owner's second stall")
def test_a_pending_reviewer_holds_only_the_shared_plans_work(db, session, library):
    boss, started = session
    pid = _open_plan(db, boss)
    _shared(db, pid, {"rev": 1, "reviewers": ONE, "sign_offs": []})
    assert plans.gate_shut(db, boss.id)

    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))
    assert started == ["bump the release version"]
    assert "build gate is closed" in asyncio.run(
        mcp_server.assign("developer", "build the schema", plan_worker=f"{pid}:schema"))
    assert [t.task_text for t in db.list_tasks()] == ["bump the release version"]


@pytest.mark.parametrize("reason", [
    pytest.param(None, marks=pytest.mark.variant("an approved card needs no exemption from an unrelated draft")),
    pytest.param("finishes the approved presets plan", marks=pytest.mark.variant("a supplied reason stays visible")),
])
def test_work_linked_to_an_older_plan_runs_alongside_the_open_one(db, session, reason):
    boss, started = session
    old = _open_plan(db, boss)
    plans.decide(db, old, 1, True, approval=PERSON_IN_APP, then_build=True)
    pid = _open_plan(db, boss)

    reply = asyncio.run(mcp_server.assign("developer", "build the schema", plan_worker=f"{old}:schema",
                                          outside_plan=reason))

    assert started == ["build the schema"] and "behind plan" not in reply
    [task] = db.list_tasks()
    assert [r["task_id"] for r in plans.to_dto(db, plans.get(db, pid))["alongside"]] == ([task.id] if reason else [])
    assert plans._board(db, plans.get(db, old))[0]["task_id"] == task.id     # its own board keeps the link


def test_requeued_card_keeps_its_own_plan_hold(db, session):
    boss, started = session
    pid = _open_plan(db, boss)
    db.add_autopilot(boss.id, enabled=False)
    db.set_milestones(boss.id, [("Presets", None, None)])
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema", milestone=1))
    [old] = db.list_tasks()
    assert tasks._cancel(db, old.id, "given up")
    other = _open_plan(db, boss)
    tasks.requeue(db, boss, db.get_workspace(old.caller_ws_id), old.id)
    [new] = db.list_tasks(state="pending")
    assert plans.assigned_task_id(db, pid, "schema") == new.id
    assert not tasks.plan_work(db, new, other)
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert started == ["schema"]


def test_stop_racing_a_start_removes_the_started_workspace_instead_of_cancelling(db, session, monkeypatch, tmp_path):
    """Dispatch claims the task between Stop's read of it as queued and its cancel: the start wins,
    and Stop removes the started worker's workspace rather than marking a live worker cancelled."""
    from brindle import agents, workspaces
    from brindle.db import Agent, Workspace

    boss, started = session
    pid = _open_plan(db, boss)

    def delegate(db_, caller, caller_ws, profile, task, mode, **kw):
        ws = Workspace("ws2", caller_ws.repo_root, "w1", "worktree", "feat/bump", "main", str(tmp_path / "w1"), None,
                       "brindle-ws2", time.time())
        db_.add_workspace(ws)
        db_.add_agent(Agent("w1", ws.id, profile, "claude", caller.id, mode, "processing", "%9", None, time.time()))
        started.append(task)
        return db_.get_agent("w1"), ws
    monkeypatch.setattr(agents, "delegate", delegate)
    removed: list[str] = []
    monkeypatch.setattr(workspaces, "remove", lambda db_, ws, **kw: removed.append(ws.id))
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)   # it waits for room
    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))
    [queued] = db.list_tasks(state="pending")

    read, raced = db.get_task, []

    def read_then_start(task_id):
        t = read(task_id)
        if task_id == queued.id and t.state == "pending" and not raced:
            raced.append(task_id)
            assert tasks._start_if_ready(db, t, "room on the machine", check_room=False)
        return t                                    # Stop goes on with the row it read: queued
    monkeypatch.setattr(db, "get_task", read_then_start)
    plans.stop_alongside(db, pid, queued.id)

    assert started == ["bump the release version"] and read(queued.id).state == "started"
    assert removed == ["ws2"]


def test_stop_cancels_a_queued_task_running_alongside_the_plan(db, session, monkeypatch):
    boss, started = session
    pid = _open_plan(db, boss)
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)   # it waits for room
    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))
    [queued] = db.list_tasks(state="pending")

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        r = client.post(f"/v1/plans/{pid}/alongside/{queued.id}/stop", json={})
    assert r.status_code == 200, r.json()
    assert db.get_task(queued.id).state == "cancelled" and started == []
    [row] = r.json()["alongside"]
    assert (row["state"], row["can_stop"]) == ("cancelled", False)
    assert queued.id in messages(db)[-1]          # its supervisor is told, as for cancel_task


def _queue_fast_fix(db, monkeypatch, depends_on=None) -> tasks.Task:
    """A fix assigned outside the open plan that stays queued, with the fast path's small-fix goal row."""
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)   # it waits for room
    asyncio.run(mcp_server.assign("developer", "fix the release build", outside_plan=HOTFIX,
                                  depends_on=depends_on))
    [task] = db.list_tasks(state="pending")
    tasks.mark_fast_path(db, task.id)
    db.set_task_milestone(task.id, "fix the release build")
    return task


@pytest.mark.variant("the SQL copy of the plan-work rule counted the fix that the Python check excludes")
def test_a_queued_alongside_fix_is_neither_counted_nor_held_by_the_plan_cancel(db, session, monkeypatch):
    boss, _ = session
    pid = _open_plan(db, boss)
    task = _queue_fast_fix(db, monkeypatch)

    counted = plans.holding_count(db, boss.id, pid)
    plans.cancel(db, pid, 1, person=True)

    assert (counted, db.cancelled_hold(task.id)) == (0, None)


@pytest.mark.variant("the alongside match named the plan open at assign time, so a later plan held the fix")
def test_alongside_work_is_separate_from_a_plan_opened_after_it_was_assigned(db, session, monkeypatch):
    boss, started = session
    first = _open_plan(db, boss)
    asyncio.run(mcp_server.assign("developer", "bump the release version", outside_plan=HOTFIX))
    [upstream] = db.list_tasks()
    fix = _queue_fast_fix(db, monkeypatch, depends_on=[upstream.branch or "w1"])
    plans.decide(db, first, 1, True, approval=PERSON_IN_APP, then_build=True)
    _open_plan(db, boss)

    db.update_task(upstream.id, state="merged")
    tasks.sweep(db)

    assert db.get_task(fix.id).state == "started" and not tasks.plan_holds(db, db.get_task(fix.id))


@pytest.mark.variant("a requeue that drops the outside-plan record: the requeued task is held by the open plan; fails on base")
def test_a_requeued_alongside_fix_stays_separate_from_the_open_plan(db, session, monkeypatch):
    boss, _ = session
    pid = _open_plan(db, boss)
    old = _queue_fast_fix(db, monkeypatch)
    assert tasks._cancel(db, old.id, "given up")

    tasks.requeue(db, boss, db.get_workspace(old.caller_ws_id), old.id)
    new = max(db.list_tasks(), key=lambda t: t.created_at)

    assert [r["task_id"] for r in plans.to_dto(db, plans.get(db, pid))["alongside"]] == [old.id, new.id]
    assert not tasks.plan_holds(db, new)


@pytest.mark.variant("a Cancel landing before the alongside row is written: it holds the fix; fails on base")
def test_a_cancel_landing_while_an_alongside_task_is_queued_holds_nothing(db, session, monkeypatch, tmp_path):
    from brindle import bus

    boss, _ = session
    (tmp_path / ".brindle").mkdir()
    (tmp_path / ".brindle" / "config.json").write_text('{"fast_path": true}')
    db.add_autopilot("boss", enabled=False)
    db.update_autopilot("boss", goal="Releases build")      # so the fast path adds its small-fix row
    pid = _open_plan(db, boss)
    publish = bus.publish

    def cancel_then_publish(db_, kind, **kw):
        if kind == "task.queued":
            plans.cancel(db_, pid, 1, person=True)      # the person's Cancel lands as the task is queued
        return publish(db_, kind, **kw)
    monkeypatch.setattr(bus, "publish", cancel_then_publish)
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)

    asyncio.run(mcp_server.assign("developer", "fix the release build", outside_plan=HOTFIX, fast_path=True,
                                  weight="light", done_when="`uv run pytest tests/test_x.py -q` passes"))
    [task] = db.list_tasks(state="pending")

    assert db.task_milestone(task.id) is not None and db.cancelled_hold(task.id) is None
