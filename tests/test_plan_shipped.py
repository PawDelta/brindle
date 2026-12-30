import asyncio

import pytest
from typer.testing import CliRunner

from brindle import autopilot, cli, mcp_server, plan_completion, plan_docs, plan_progress, plans, tasks, visual_offers
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.service.errors import ServiceError
from test_plans import PLAN, _shared, git_session, session  # noqa: F401 - fixtures
from plan_drafts import waiting_draft


@pytest.fixture
def building(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "one", "title": "First", "test": "check one"},
        {"id": "two", "title": "Second", "test": "check two"},
    ], plan_id=waiting_draft(db)).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    db.add_autopilot(boss.id, enabled=False)
    return pid


@pytest.mark.variant("Every card merged and every milestone passed must not ship the plan: only a person does.")
def test_only_merged_work_finishes_cards_and_nothing_ships_the_plan(db, building, session):
    boss, _ = session
    db.set_milestones(boss.id, [("Another title", "check one", None), ("Second", "integration check", None)])
    for milestone in db.milestones(boss.id):
        task = tasks.enqueue(db, boss, db.get_workspace(boss.workspace_id), "developer", "implement", "async",
                             isolate=True, branch=None, done_when=None, files=None, depends_on=None,
                             milestone=milestone.title)
        assert plans._board(db, plans.get(db, building))[milestone.position - 1]["task_id"] == task.id
        db.record_check(milestone.id, True, "ok")
    assert [w["state"] for w in plans._board(db, plans.get(db, building))] == ["queued", "queued"]
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    p = plans.get(db, building)
    assert [w["state"] for w in plans._board(db, p)] == ["merged", "merged"]
    assert plans.phase(db, building) == "building"
    _shared(db, building, {})
    assert plans.library_progress(db, p)["plan_phase"] == "building"


def moved(stage: str, at: int) -> dict:
    """The ownership fields the Library answers after a move by hand to ``stage``."""
    mark = {"stage": stage, "by": {"id": "me", "name": "Me"}, "at": at}
    return {"moved": mark if stage == "shipped" else None, "last_move": mark}


@pytest.mark.parametrize("draft,back", [
    pytest.param("open", "paused", marks=pytest.mark.variant(
        "A build paused by a draft must come back paused, or nothing says why its queued work waits.")),
    pytest.param("discarded", "building", marks=pytest.mark.variant(
        "The draft was discarded while the plan was shipped: coming back paused would have no way out.")),
    pytest.param("approved", "approved", marks=pytest.mark.variant(
        "A newer version nobody built must not read as building on the strength of the earlier one's work.")),
])
def test_undoing_shipped_puts_the_version_back_where_it_was(db, building, assign_card, monkeypatch, draft, back):
    assign_card("one", "one")
    db.update_task(db.list_tasks()[0].id, state="started")
    if draft != "approved":
        _shared(db, building, {})
    monkeypatch.setattr(plans, "_library_draft", lambda *a, **k: None)
    monkeypatch.setattr(plans, "_library_discard", lambda *a, **k: None)
    rev = plans.start_draft(db, building, author=plan_docs.PERSON)["draft_rev"]
    if draft == "approved":
        plans.decide(db, building, rev, True, approval=PERSON_IN_APP, then_build=False)
        _shared(db, building, {})       # after: approving a shared plan asks the Library
    po.apply_ownership(db, building, moved("shipped", 100))
    assert po.is_shipped(db, building)
    if draft == "discarded":
        plans.discard_draft(db, building, approval=PERSON_IN_APP)
    po.apply_ownership(db, building, moved("approved", 200))
    assert db.latest_plan_version(building)["state"] == back


@pytest.mark.variant("a mark already stored here comes again after a newer approval: it shipped the new version too")
def test_a_version_approved_after_the_ship_is_not_marked_by_the_same_mark(db, building, monkeypatch):
    """The Library keeps the mark until a Build: a sync that reads it again must leave the new version to build."""
    monkeypatch.setattr(plans, "_library_draft", lambda *a, **k: None)
    _shared(db, building, {})
    po.apply_ownership(db, building, moved("shipped", 100))
    db.conn.execute("DELETE FROM plan_shares")      # approving and building a shared plan ask the Library
    rev = plans.start_draft(db, building, author=plan_docs.PERSON)["draft_rev"]
    plans.decide(db, building, rev, True, approval=PERSON_IN_APP, then_build=False)
    _shared(db, building, moved("shipped", 100))
    again = moved("shipped", 100)
    again["moved"]["by"] = {**again["moved"]["by"], "name": "Renamed since"}
    po.apply_ownership(db, building, again)
    assert not po.is_shipped(db, building)
    po.apply_ownership(db, building, moved("shipped", 300))
    assert po.is_shipped(db, building)      # marked again: this version's own


@pytest.mark.parametrize("read", [
    pytest.param({}, id="earlier", marks=pytest.mark.variant(
        "A sync's read made before the ship lands after it: it must not take the mark back.")),
    pytest.param({"assigned": {"by": {"id": "me", "name": "Me"}, "at": 100}}, id="same-second", marks=pytest.mark.variant(
        "Times are whole seconds: a read of another change made in the ship's second dates as late as the ship.")),
])
def test_a_read_from_before_the_ship_does_not_undo_it(db, building, read):
    _shared(db, building, {})
    po.apply_ownership(db, building, moved("shipped", 100))
    po.apply_ownership(db, building, {"moved": None, "last_move": None, **read})
    assert po.is_shipped(db, building)


@pytest.mark.variant("A newer version is marked shipped unbuilt while the earlier one's workers run.")
def test_progress_stays_the_running_builds_when_an_unbuilt_version_is_shipped(db, building):
    rev = plans.start_draft(db, building, author=plan_docs.PERSON)["draft_rev"]
    plans.decide(db, building, rev, True, approval=PERSON_IN_APP, then_build=False)
    po.ship(db, building, "shipped")
    assert db.latest_plan_version(building)["version"] == 2
    assert plan_progress.building(db, building)["version"] == 1


@pytest.mark.variant("Shipped by hand without ever being built: there is no build whose work is left to record.")
def test_a_shipped_plan_never_built_takes_no_completion(db, git_session):
    boss = git_session[0]
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[{"id": "one", "title": "First", "test": "check one"}], plan_id=waiting_draft(db)).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=False)
    po.ship(db, pid, "shipped")
    with pytest.raises(ServiceError) as refused:
        plan_completion.complete_plan_card(db, boss, pid, "one", 1, "finished")
    assert refused.value.code == "not_building"


@pytest.mark.variant("A race: the answer to Undo arrives after a newer Ship was applied here.")
def test_a_late_answer_to_undo_does_not_take_off_a_newer_ship(db, building, monkeypatch):
    _shared(db, building, {})
    po.apply_ownership(db, building, moved("shipped", 100))

    def server(*a, **kw):
        po.apply_ownership(db, building, moved("shipped", 300))
        return moved("approved", 200)
    monkeypatch.setattr(po, "_server", server)
    po.ship(db, building, "approved")
    assert plans.phase(db, building) == "shipped"


@pytest.mark.variant("A race: the plan is shared after it was read as never shared.")
def test_a_plan_shared_while_it_is_marked_shipped_is_not_marked_here_alone(db, building, monkeypatch):
    resolve = po._resolve

    def then_shared(*a):
        found = resolve(*a)
        _shared(db, building, {})
        return found
    monkeypatch.setattr(po, "_resolve", then_shared)
    with pytest.raises(ServiceError) as refused:
        po.ship(db, building, "shipped")
    assert refused.value.code == po.CONFLICT
    assert plans.phase(db, building) == "building"


@pytest.mark.variant("The Library has only an older version: asked without a revision, it would ship that one.")
@pytest.mark.parametrize("version", [1, None], ids=["reminder", "command line, which names no version"])
def test_a_version_the_library_does_not_have_is_not_shipped(db, building, monkeypatch, version):
    _shared(db, building, {}, local_rev=0)
    library = {"head": 4, "shipped": None}

    def server(action, doc, body, **kw):
        if body["rev"] != library["head"]:
            raise ServiceError(po.CONFLICT, "not the newest revision", 409)
        library["shipped"] = body["rev"]
        return moved("shipped", 100)

    monkeypatch.setattr(po, "_server", server)
    with pytest.raises(ServiceError) as refused:
        po.ship(db, building, "shipped", version=version)
    assert refused.value.code == po.CONFLICT
    assert plans.phase(db, building) == "building" and library["shipped"] is None
    # Approved before it was shared, so the version itself never names a revision: the share does, once synced.
    _shared(db, building, {}, remote_rev=4)
    assert db.latest_plan_version(building)["library_rev"] is None
    po.ship(db, building, "shipped", version=version)
    assert library["shipped"] == 4 and po.is_shipped(db, building)


@pytest.mark.variant("An approved final audit must not ship a plan whose cards are still queued.")
def test_final_audit_leaves_the_plan_building(db, building, session, monkeypatch):
    boss, _ = session
    task = tasks.enqueue(db, boss, db.get_workspace(boss.workspace_id), "developer", "left over", "async",
                         isolate=True, branch=None, done_when=None, files=None, depends_on=None)
    db.conn.execute("INSERT INTO plan_tasks VALUES (?,?,?)", (building, "one", task.id))
    db.set_milestones(boss.id, [("Delivered", "true", None)])
    db.record_check(db.milestones(boss.id)[0].id, True, "ok")
    db.update_autopilot("boss", audit_sha="abc", state="auditing")
    monkeypatch.setattr(autopilot, "_commit", lambda *args, **kwargs: "abc")
    autopilot.record_audit(db, "boss", True, "Verified delivery")
    assert db.get_autopilot(boss.id).state == "done"
    assert plans.to_dto(db, plans.get(db, building))["phase"] == "building"


@pytest.mark.variant("A version an audit stored as shipped goes back to building, once: a later mark survives.")
def test_migration_unships_automatically_shipped_versions_once(db, building):
    state = lambda: db.plan_versions(building)[0]["state"]
    db.conn.execute("ALTER TABLE plan_versions DROP COLUMN shipped_at")     # as an older brindle left it
    db.conn.execute("UPDATE plan_versions SET state='shipped'")
    db.migrate_automatic_shipped()
    assert state() == "building"
    db.conn.execute("UPDATE plan_versions SET state='shipped'")
    db.migrate_automatic_shipped()
    assert state() == "shipped"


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


@pytest.mark.parametrize("done_by", [
    pytest.param("task", marks=pytest.mark.variant("A merged explicit assignment must not hide later work.")),
    pytest.param("supervisor", marks=pytest.mark.variant("A direct completion must not hide later work.")),
])
def test_milestone_work_after_every_card_merged_takes_the_card(db, building, assign_card, git_session, done_by):
    assign_card("other", "two")
    other, = db.list_tasks()
    db.update_task(other.id, state="merged")
    if done_by == "supervisor":
        plan_completion.complete_plan_card(db, git_session[0], building, "one", 1, "finished")
    else:
        assign_card("first", "one")
        first = next(t for t in db.list_tasks() if t.task_text == "first")
        db.update_task(first.id, state="merged")
    assign_card("more work")
    more = next(t for t in db.list_tasks() if t.task_text == "more work")
    card = plans._board(db, plans.get(db, building))[0]
    assert (card.get("task_id"), card["state"]) == (more.id, "queued")


@pytest.mark.parametrize("queued_first", [
    pytest.param(False, marks=pytest.mark.variant("A finished plan's matching card must not make the link ambiguous.")),
    pytest.param(True, marks=pytest.mark.variant("Work queued behind an open plan must not go to the finished one.")),
])
def test_milestone_work_goes_to_the_new_plan_not_the_finished_one(db, building, assign_card, session, queued_first):
    for card in ("one", "two"):
        assign_card(card, card)
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    visual_offers.person_spoke(db, session[0], "Make another planning doc.")
    newer = mcp_server.propose_plan(PLAN, split=[{"id": "one", "title": "First", "test": "check one"}], plan_id=waiting_draft(db)).split()[2]
    if queued_first:
        assign_card("new work")
    plans.decide(db, newer, 1, True, approval=PERSON_IN_APP, then_build=True)
    if not queued_first:
        assign_card("new work")
    task = next(t for t in db.list_tasks() if t.task_text == "new work")
    assert plans._board(db, plans.get(db, newer))[0].get("task_id") == task.id
    assert plans._board(db, plans.get(db, building))[0]["state"] == "merged"


@pytest.mark.variant("Later work whose worker was removed must not keep a finished card from reading as merged.")
def test_removed_worker_does_not_hold_a_finished_card(db, building, assign_card):
    for card in ("one", "two"):
        assign_card(card, card)
    for task in db.list_tasks():
        db.update_task(task.id, state="merged")
    assign_card("more work")
    more = next(t for t in db.list_tasks() if t.task_text == "more work")
    assert plans._board(db, plans.get(db, building))[0]["state"] == "queued"
    db.update_task(more.id, state="started", agent_id="removed")
    assert plans._board(db, plans.get(db, building))[0]["state"] == "merged"


@pytest.mark.parametrize("paused", [
    pytest.param(False, marks=pytest.mark.variant("Milestone work queued while the plan is open links at Build.")),
    pytest.param(True, marks=pytest.mark.variant("Work queued during a pause links when the discard resumes it.")),
])
def test_milestone_work_queued_before_building_shows_on_board(db, session, monkeypatch, paused):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[{"id": "one", "title": "First", "test": "check one"}], plan_id=waiting_draft(db)).split()[2]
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
    card = plans._board(db, plans.get(db, building))[0]
    assert (card["task_id"], card["state"]) == (by_text["replacement"].id, "working")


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


@pytest.mark.parametrize("how", [
    pytest.param("undo", marks=pytest.mark.variant("The Library answers with no move recorded: the mark must still come off")),
    pytest.param("build", marks=pytest.mark.variant("Build claims it on the Library, then must start it here")),
])
def test_a_mark_made_before_sharing_comes_off_with_the_librarys_answer(db, session, monkeypatch, how):
    """The Library never had the mark, so its answer records no move back."""
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    po.ship(db, pid, "shipped")
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    me = {"id": "me", "name": "Me"}
    claim = {"by": me, "at": 1796000300, "state": "claimed", "rev": 1}
    monkeypatch.setattr(po, "_server", lambda action, *a, **kw: {
        "owner": me, "build": claim if action == po.BUILD else None, "moved": None, "last_move": None})
    if how == "undo":
        assert po.ship(db, pid, "approved")["phase"] == plans.phase(db, pid) == "approved"
    else:
        po.build_from_board(db, "doc", 1)
        assert plans.phase(db, pid) == "building"
