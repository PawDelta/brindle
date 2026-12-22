import asyncio

import pytest
from typer.testing import CliRunner

from brindle import autopilot, cli, mcp_server, plan_completion, plan_docs, plans, tasks, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.service.errors import ServiceError
from test_plans import PLAN, _shared, git_session, session  # noqa: F401 - fixtures


@pytest.fixture
def building(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "one", "title": "First", "test": "check one"},
        {"id": "two", "title": "Second", "test": "check two"},
    ]).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    db.add_autopilot(boss.id, enabled=False)
    return pid


def test_milestone_work_ships_completed_board(db, building, session):
    boss, _ = session
    db.set_milestones(boss.id, [("Another title", "check one", None), ("Second", "integration check", None)])
    first, second = db.milestones(boss.id)
    for milestone in (first, second):
        task = tasks.enqueue(db, boss, db.get_workspace(boss.workspace_id), "developer", "implement", "async",
                             isolate=True, branch=None, done_when=None, files=None, depends_on=None,
                             milestone=milestone.title)
        board = plans._board(db, plans.get(db, building))
        assert board[milestone.position - 1]["task_id"] == task.id
        assert plans.phase(db, building) == "building"
        db.record_check(milestone.id, True, "ok")
    assert [w["state"] for w in plans._board(db, plans.get(db, building))] == ["merged", "merged"]
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("An approved final audit must ship the plan even when every board card is still queued.")
def test_final_audit_ships_building_version(db, building, session, monkeypatch):
    boss, _ = session
    # A task left over on a card must not reopen a version the audit shipped.
    task = tasks.enqueue(db, boss, db.get_workspace(boss.workspace_id), "developer", "left over", "async",
                         isolate=True, branch=None, done_when=None, files=None, depends_on=None)
    db.conn.execute("INSERT INTO plan_tasks VALUES (?,?,?)", (building, "one", task.id))
    db.update_autopilot("boss", audit_sha="abc")
    monkeypatch.setattr(autopilot, "_commit", lambda *args, **kwargs: "abc")
    autopilot.record_audit(db, "boss", True, "Verified delivery")
    p = plans.get(db, building)
    assert plans.to_dto(db, p)["phase"] == "shipped"
    _shared(db, building, {})
    assert plans.library_progress(db, p)["plan_phase"] == "shipped"
    assert [w["state"] for w in plans.doc_tasks(db, "doc")] == ["queued", "queued"]


def test_status_of_merged_and_cancelled_cards(db, building, session):
    boss, _ = session
    for card, state in [("one", "merged"), ("two", "cancelled")]:
        task = tasks.enqueue(db, boss, db.get_workspace(boss.workspace_id), "developer", card, "async",
                             isolate=True, branch=None, done_when=None, files=None, depends_on=None)
        db.conn.execute("INSERT INTO plan_tasks VALUES (?,?,?)", (building, card, task.id))
        db.update_task(task.id, state=state)
    result = CliRunner().invoke(cli.app, ["plans", "status", building])
    assert result.exit_code == 0, result.exception
    assert [line.split()[:2] for line in result.stdout.splitlines()] == [
        [building, "building"], ["one", "merged"], ["two", "cancelled"]]


@pytest.fixture
def assign_card(db, building, monkeypatch):
    db.set_milestones("boss", [("First", "check one", None)])
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)

    def assign(text, card=None):
        scope = {"plan_worker": f"{building}:{card}"} if card else {"milestone": 1}
        asyncio.run(mcp_server.assign("developer", text, **scope))

    return assign


@pytest.mark.variant("A milestone that passed before its work was queued must not merge the card or ship the plan.")
def test_stale_milestone_pass_does_not_ship(db, building, assign_card):
    assign_card("other", "two")
    other, = db.list_tasks()
    db.update_task(other.id, state="merged")
    milestone, = db.milestones("boss")
    db.record_check(milestone.id, True, "ok")
    assign_card("new work")
    assert plans._board(db, plans.get(db, building))[0]["state"] == "queued"
    assert plans.phase(db, building) == "building"
    db.record_check(milestone.id, True, "ok")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.parametrize("done_by", [
    pytest.param("milestone", marks=pytest.mark.variant("The pass that shipped the card must not hide later work.")),
    pytest.param("task", marks=pytest.mark.variant("A merged explicit assignment must not hide later work.")),
    pytest.param("supervisor", marks=pytest.mark.variant("A direct completion must not hide later work.")),
])
def test_milestone_work_after_shipping_builds_again(db, building, assign_card, git_session, done_by):
    assign_card("other", "two")
    other, = db.list_tasks()
    db.update_task(other.id, state="merged")
    if done_by == "supervisor":
        plan_completion.complete_plan_card(db, git_session[0], building, "one", 1, "finished")
    elif done_by == "task":
        assign_card("first", "one")
        first = next(t for t in db.list_tasks() if t.task_text == "first")
        db.update_task(first.id, state="merged")
    else:
        assign_card("first")
        db.record_check(db.milestones("boss")[0].id, True, "ok")
    assert plans.phase(db, building) == "shipped"
    assign_card("more work")
    more = next(t for t in db.list_tasks() if t.task_text == "more work")
    card = plans._board(db, plans.get(db, building))[0]
    assert (card.get("task_id"), card["state"]) == (more.id, "queued")
    assert plans.phase(db, building) == "building"
    db.update_task(more.id, state="merged")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("A draft on a shipped plan must read as a draft, not a paused build, and its discard as shipped.")
def test_draft_on_shipped_plan_pauses_nothing(db, building, assign_card):
    for card in ("one", "two"):
        assign_card(card, card)
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    assert plans.start_draft(db, building, author=plan_docs.PERSON)["paused"] is False
    assert plans.phase(db, building) == "draft"
    assert plan_docs.version_dto(db, building, 1)["state"] == "shipped"
    plans.discard_draft(db, building, approval=PERSON_IN_APP)
    assert plans.phase(db, building) == "shipped"


@pytest.mark.parametrize("queued_first", [
    pytest.param(False, marks=pytest.mark.variant("A shipped plan's matching card must not make the link ambiguous.")),
    pytest.param(True, marks=pytest.mark.variant("Work queued behind an open plan must not reopen the shipped one.")),
])
def test_milestone_work_goes_to_the_new_plan_not_the_shipped_one(db, building, assign_card, session, queued_first):
    for card in ("one", "two"):
        assign_card(card, card)
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    visual_offers.person_spoke(db, session[0], "Make another planning doc.")
    newer = mcp_server.propose_plan(PLAN, split=[{"id": "one", "title": "First", "test": "check one"}]).split()[2]
    if queued_first:
        assign_card("new work")
    plans.decide(db, newer, 1, True, approval=PERSON_IN_APP, then_build=True)
    if not queued_first:
        assign_card("new work")
    task = next(t for t in db.list_tasks() if t.task_text == "new work")
    assert plans._board(db, plans.get(db, newer))[0].get("task_id") == task.id
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("Later work whose worker was removed must not keep a finished card from reading as merged.")
def test_removed_worker_does_not_hold_a_finished_card(db, building, assign_card):
    for card in ("one", "two"):
        assign_card(card, card)
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    assign_card("more work")
    more = next(t for t in db.list_tasks() if t.task_text == "more work")
    assert plans.phase(db, building) == "building"
    db.update_task(more.id, state="started", agent_id="removed")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.parametrize("paused", [
    pytest.param(False, marks=pytest.mark.variant("Milestone work queued while the plan is open links at Build.")),
    pytest.param(True, marks=pytest.mark.variant("Work queued during a pause links when the discard resumes it.")),
])
def test_milestone_work_queued_before_building_shows_on_board(db, session, monkeypatch, paused):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[{"id": "one", "title": "First", "test": "check one"}]).split()[2]
    db.add_autopilot(boss.id, enabled=False)
    db.set_milestones(boss.id, [("First", "check one", None)])
    monkeypatch.setattr(tasks, "start_in_background", lambda task_id: None)
    if paused:
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
        plans.start_draft(db, pid, author=plan_docs.PERSON)
    asyncio.run(mcp_server.assign("developer", "queued work", milestone=1))
    task, = db.list_tasks()
    if paused:
        plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    else:
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert plans._board(db, plans.get(db, pid))[0].get("task_id") == task.id


@pytest.mark.variant("A new version must keep the milestone work of its cards, done or still running.")
def test_milestone_work_carries_to_the_next_version(db, building, assign_card):
    db.set_milestones("boss", [("First", "check one", None), ("Second", "check two", None)])
    for n, text in ((1, "done"), (2, "running")):
        asyncio.run(mcp_server.assign("developer", text, milestone=n))
    by_text = {t.task_text: t for t in db.list_tasks()}
    for task in by_text.values():
        tasks.start_queued(db, task)
    db.update_task(by_text["done"].id, state="merged")
    draft = plans.start_draft(db, building, author=plan_docs.PERSON)["draft_rev"]
    plans.decide(db, building, draft, True, approval=PERSON_IN_APP, then_build=True)
    board = plans._board(db, plans.get(db, building))
    assert [(w.get("task_id"), w["state"]) for w in board] == [
        (by_text["done"].id, "merged"), (by_text["running"].id, "working")]
    db.update_task(by_text["running"].id, state="merged")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("A cancelled explicit link must not ship a card whose milestone replacement is running.")
def test_cancelled_assignment_replaced_by_milestone(db, building, assign_card):
    assign_card("original", "one")
    original, = db.list_tasks()
    db.update_task(original.id, state="cancelled")
    assign_card("replacement")
    assign_card("other", "two")
    by_text = {t.task_text: t for t in db.list_tasks()}
    tasks.start_queued(db, by_text["replacement"])
    db.update_task(by_text["other"].id, state="merged")
    assert plans.phase(db, building) == "building"
    card = plans._board(db, plans.get(db, building))[0]
    assert (card["task_id"], card["state"]) == (by_text["replacement"].id, "working")
    db.update_task(by_text["replacement"].id, state="merged")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("A milestone-only assignment must block a supervisor from completing its card directly.")
def test_milestone_task_blocks_direct_completion(db, building, assign_card, git_session):
    assign_card("milestone work")
    with pytest.raises(ServiceError) as error:
        plan_completion.complete_plan_card(db, git_session[0], building, "one", 1, "finished")
    assert error.value.code == "linked"
    assert plans.direct_completions(db, building) == {}


@pytest.mark.parametrize("concurrent", [
    pytest.param(False, marks=pytest.mark.variant("An existing milestone assignment must prevent another enqueue.")),
    pytest.param(True, marks=pytest.mark.variant("A milestone assignment can win after the initial card lookup.")),
])
def test_milestone_task_keeps_card_claim(db, building, assign_card, monkeypatch, concurrent):
    if concurrent:
        check = mcp_server._Request.link_plan

        def race(req, *args):
            result = check(req, *args)
            with monkeypatch.context() as inner:
                inner.setattr(mcp_server._Request, "link_plan", check)
                assign_card("milestone work")
            return result

        monkeypatch.setattr(mcp_server._Request, "link_plan", race)
    else:
        assign_card("milestone work")
    assign_card("duplicate", "one")
    queued = db.list_tasks()
    assert len(queued) == (2 if concurrent else 1)
    live = [t for t in queued if t.state != "cancelled"]
    assert [t.task_text for t in live] == ["milestone work"]
    assert plans._board(db, plans.get(db, building))[0]["task_id"] == live[0].id
