"""Linking a session to a plan, shipping one by hand, and the Inbox's "Ready to ship?"."""

import asyncio
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from brindle import autopilot, cli, identity_lock, mcp_server, plan_docs, plans, repos, sessions, visual_offers, visuals
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import holds, peer, routes_read
from brindle.daemon.app import build_app
from brindle.db import DB, GOAL_REACHED_MARK, Agent, Workspace
from brindle.pro import analysis_docs as ad
from brindle.service import inbox
from brindle.service.errors import ServiceError
from test_plan_take import DOC, KEY, VIEW, Crash, board  # noqa: F401 - board is a fixture
from test_plan_taken import approved_shared_plan, library, mine, ownership  # noqa: F401 - library is a fixture
from test_plans import AUTH, PLAN, TOKEN, _shared, session  # noqa: F401 - session is a fixture
from plan_drafts import waiting_draft

CARDS = [{"id": "schema", "title": "Schema"}, {"id": "ui", "title": "UI"}]


def supervisor(db, boss, agent_id: str) -> Agent:
    """Another session in the same repository."""
    agent = Agent(agent_id, boss.workspace_id, "supervisor", "claude", None, "interactive", "idle", "%3", None,
                  time.time(), headless=1)
    db.add_agent(agent)
    return agent


def written_plan(db, root: Agent, *, build: bool = False) -> str:
    """A never-shared plan approved (and, with ``build``, building) in ``root``'s session."""
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    pid = plans.propose(db, root, PLAN, split=CARDS, plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    if build:
        plans.build(db, pid, 1, approval=PERSON_IN_APP)
    return pid


def as_built(db, plan_id: str, library_rev: int | None = None) -> None:
    """Version 2 of the plan, version 1 updated to match the code (``plan_as_built._finish``)."""
    with db.tx() as c:
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at, built_at,"
                  " library_rev, as_built_commit, as_built_by) SELECT plan_id, 2, rev, state, asked_by, asked_at,"
                  " approved_at, built_at, ?, 'abc', 'boss' FROM plan_versions WHERE plan_id=? AND version=1",
                  (library_rev, plan_id))
        c.execute("UPDATE plan_versions SET state='archived', archived_at=1 WHERE plan_id=? AND version=1", (plan_id,))


def assign(monkeypatch, session_id: str, plan_id: str, card: str) -> None:
    monkeypatch.setenv("BRINDLE_AGENT_ID", session_id)
    asyncio.run(mcp_server.assign("developer", card, plan_worker=f"{plan_id}:{card}"))


def task_of(db, plan_id: str, card: str) -> str | None:
    row = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=? AND worker_id=?", (plan_id, card)).fetchone()
    return row["task_id"] if row else None


def reach_goal(db, root_id: str) -> None:
    """The session's goal reached: its one milestone's check has just passed."""
    if not db.milestones(root_id):
        if db.get_autopilot(root_id) is None:
            db.add_autopilot(root_id, enabled=False)
        db.set_milestones(root_id, [("Delivered", "true", None)])
    db.record_check(db.milestones(root_id)[0].id, True, "ok")
    db.update_autopilot(root_id, state="done")


def ship_ready(db) -> list:
    return [i for i in inbox.items(db, None, panes={}) if i.kind == "plan_ship_ready"]


def refused(code: str, call) -> None:
    with pytest.raises(ServiceError) as e:
        call()
    assert e.value.code == code


@pytest.mark.variant("the plan that leaves is the one its session is building: the next one's queued work was held with it")
def test_linking_a_plan_leaves_the_work_queued_behind_the_sessions_other_plan(db, session):
    boss, started = session
    supervisor(db, boss, "other")
    building = written_plan(db, boss, build=True)
    waiting = written_plan(db, boss)
    db.add_autopilot("boss", enabled=False)
    db.set_milestones("boss", [("Work for the second", None, None)])
    asyncio.run(mcp_server.assign("developer", "second's work", milestone=1))
    assert started == []

    po.link_session(db, building, "other")
    plans.build(db, waiting, 1, approval=PERSON_IN_APP)
    assert started == ["second's work"]


@pytest.mark.variant("the receiving session never proposed the plan, so adding milestones reopened the planning offer")
def test_reconciling_a_linked_build_does_not_offer_to_plan_it_again(db, session):
    boss, _ = session
    supervisor(db, boss, "other")
    db.add_autopilot("other")
    pid = written_plan(db, boss)
    po.link_session(db, pid, "other")
    autopilot.set_goal(db, "other", "Build presets", [(f"Requirement {i}", "true", None) for i in range(5)])
    assert plans.holding(db, "other") is None


def test_cli_links_the_calling_session_through_the_daemon(db, session, monkeypatch):
    boss, started = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    assign(monkeypatch, "boss", pid, "schema")          # queued behind the unbuilt plan
    queued = task_of(db, pid, "schema")
    assert queued and not started

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        class Connection:
            def __init__(self, seconds):
                pass

            def request(self, method, path, body, headers):
                self.got = app.request(method, path, content=body, headers=headers)

            def getresponse(self):
                got = self.got
                return type("Response", (), {"status": got.status_code, "read": lambda _: got.content})()

            def close(self):
                pass

        monkeypatch.setattr(holds, "daemon_connection", Connection)
        monkeypatch.setenv("BRINDLE_AGENT_ID", "other")
        before = db.conn.execute("SELECT MAX(id) FROM inbox").fetchone()[0] or 0
        first = CliRunner().invoke(cli.app, ["plans", "link", pid])
        assert first.exit_code == 0, first.output
        assert plans.get(db, pid)["root_id"] == "other" and plans.phase(db, pid) == "building"
        # The old session's queued work doesn't start behind the new one's back, and its card is free.
        assert not started and task_of(db, pid, "schema") is None
        assert CliRunner().invoke(cli.app, ["plans", "link", pid]).exit_code == 0      # twice does no harm
        # The session it went to is told, once: `--session` may name one that didn't run the command.
        assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='other' AND id>?", (before,)).fetchone()[0] == 1
        assign(monkeypatch, "other", pid, "schema")
        assert started == ["schema"]

        # Refused while its worker runs there: the command exits non-zero with the code.
        monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
        back = CliRunner().invoke(cli.app, ["plans", "link", pid])
        assert back.exit_code != 0 and po.TASK_RUNNING in back.output
        assert plans.get(db, pid)["root_id"] == "other"


@pytest.mark.parametrize("meanwhile, code", [
    pytest.param("moved", po.CLAIMED, id="two-links-at-once"),
    pytest.param("planning", po.SESSION_HAS_PLAN, id="target-holds-another-plan", marks=pytest.mark.variant(
        "a session already holding a plan must refuse a second one, or that plan can never be built there")),
    pytest.param("updated", "as_built", id="as-built-never-built", marks=pytest.mark.variant(
        "a plan that records the code as it is has nothing to build: a link must not start its build")),
    pytest.param("updated-built", "as_built", id="as-built-once-built", marks=pytest.mark.variant(
        "its build is over: a link must not start another")),
    pytest.param("cancelled", po.NOT_APPROVED, id="cancelled-before-the-write"),
    pytest.param("shared", po.CONFLICT, id="shared-before-the-write"),
])
def test_a_never_shared_link_is_refused_and_leaves_the_plan(db, session, monkeypatch, meanwhile, code):
    boss, _ = session
    other, third = supervisor(db, boss, "other"), supervisor(db, boss, "third")
    pid = written_plan(db, boss, build=meanwhile == "updated-built")
    holder, phase = "boss", plans.phase(db, pid)
    if meanwhile.startswith("updated"):
        as_built(db, pid)
    elif meanwhile == "planning":
        written_plan(db, other)
    elif meanwhile in ("cancelled", "shared"):
        real = po._attach

        def changed_first(*a, **kw):
            if meanwhile == "shared":
                _shared(db, pid, {})
            else:
                db.conn.execute("UPDATE plans SET state='cancelled' WHERE id=?", (pid,))
            real(*a, **kw)

        monkeypatch.setattr(po, "_attach", changed_first)
    else:
        real = po._attach

        def second_link_first(db_, plan_id, root_id, **kw):
            monkeypatch.setattr(po, "_attach", real)
            real(db_, plan_id, third.id)                # the other link lands between our read and our write
            real(db_, plan_id, root_id, **kw)

        monkeypatch.setattr(po, "_attach", second_link_first)
        holder, phase = "third", "building"
    refused(code, lambda: po.link_session(db, pid, "other"))
    assert (plans.get(db, pid)["root_id"], plans.phase(db, pid)) == (holder, phase)
    assert (plans.get(db, pid)["state"] == "cancelled") == (meanwhile == "cancelled")


def test_a_never_shared_plan_ships_moves_back_and_a_link_clears_the_mark(db, session, monkeypatch):
    boss, started = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)

    # Its Library copy, once the background save made one.
    copy = {"doc_id": "doc_private", "kind": "design", "title": "Copy", "created_at": 1.0,
            "source": {"kind": "goal", "ref": pid, "session": "boss"}}
    saved = []
    monkeypatch.setattr(routes_read, "_own_docs", lambda *a, **k: [dict(d) for d in saved])

    def listed_phase():
        with TestClient(build_app(TOKEN), headers=AUTH) as app:
            docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
        return [d["draft"]["phase"] if "draft" in d else (d["doc_id"], d.get("plan_phase"), d.get("plan_version"))
                for d in docs if d["doc_id"] in (pid, "doc_private")]

    def shipped_at():
        return db.conn.execute("SELECT shipped_at FROM plan_versions WHERE plan_id=?", (pid,)).fetchone()[0]

    assign(monkeypatch, "boss", pid, "ui")              # queued behind the unbuilt plan
    queued = task_of(db, pid, "ui")
    assert po.ship(db, pid, "shipped")["phase"] == "shipped"
    assert shipped_at() is not None
    # Shipping approves no Build: what waited for one still waits, after a draft is discarded too.
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert not started and plans.holding(db, boss.id)["id"] == pid
    assert listed_phase() == ["shipped"]               # its session is still there: it must not drop off the list
    # So it still holds the session: no other plan is linked in behind it, and Build doesn't claim to have built it.
    waiting = written_plan(db, supervisor(db, boss, "third"))
    refused(po.SESSION_HAS_PLAN, lambda: po.link_session(db, waiting, boss.id))
    refused("not_approved", lambda: plans.build(db, pid, 1, approval=PERSON_IN_APP))
    assert po.ship(db, pid, "approved")["phase"] == "approved"
    assert shipped_at() is None
    assert plans.get(db, pid)["state"] == "open" and db.get_task(queued).state != "cancelled"

    po.ship(db, pid, "shipped")
    po.link_session(db, pid, "other")
    assert plans.phase(db, pid) == "building" and not po.is_shipped(db, pid)
    assert listed_phase() == ["building"]              # nor while it is built
    db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (pid,))
    saved.append(copy)
    assert listed_phase() == [("doc_private", "building", 1)]   # its saved copy, with its folder and shares, says so
    db.conn.execute("UPDATE plan_versions SET state='approved' WHERE plan_id=?", (pid,))
    assert listed_phase() == [("doc_private", "approved", 1)]   # approved, not being built: it can be marked shipped too

    def row():
        with TestClient(build_app(TOKEN), headers=AUTH) as app:
            docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
        return next(d for d in docs if d["doc_id"] in (pid, "doc_private"))

    def behind():
        return row().get("copy_rev"), plans.to_dto(db, plans.get(db, pid))["library_rev"]

    # The revision of the copy that holds this version: the Library's mark is offered for that one alone.
    assert behind() == (None, None)
    latest = db.latest_plan_version(pid)
    db.conn.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev, local_version) VALUES (?,'me',?,?)",
                    (pid, latest["rev"], latest["version"]))
    assert behind() == (None, None)     # in which of the Library's revisions isn't known
    db.conn.execute("UPDATE plan_library_saves SET remote_rev=7")
    assert behind() == (7, 7)
    # Its own row, while no Build began: nothing reads the copy for it, private and listed as it may be.
    db.conn.execute("UPDATE plans SET state='open' WHERE id=?", (pid,))
    assert "draft" in row() and row()["copy_unchecked"]
    saved[0]["shared_with"] = [{"kind": "group", "id": "g1"}]
    assert "draft" in row() and row()["copy_unchecked"]
    saved.clear()
    assert row()["copy_unchecked"]
    # A sign-in may still show the copy; someone whose plan has no Library has none to ask about.
    listing = routes_read._own_docs
    for lifts in ({"sign_in": True}, {}):
        def no_library(*a, lifts=lifts, **k):
            raise ServiceError("not_entitled", "no Library", 402, **lifts)
        monkeypatch.setattr(routes_read, "_own_docs", no_library)
        assert row().get("copy_unchecked", False) == bool(lifts)
    monkeypatch.setattr(routes_read, "_own_docs", listing)
    del copy["shared_with"]
    saved.append(copy)
    db.conn.execute("UPDATE plans SET state='approved' WHERE id=?", (pid,))
    monkeypatch.setattr(po, "_read_design", lambda *a, **kw: {})        # its Library has no mark to undo
    db.conn.execute("UPDATE plan_versions SET state='building' WHERE plan_id=?", (pid,))

    assign(monkeypatch, "other", pid, "schema")
    assert started == ["schema"]
    assert po.ship(db, pid, "shipped")["phase"] == "shipped"       # allowed while its build runs
    assert listed_phase() == ["shipped"]
    copy["shared_with"] = [{"kind": "team", "id": "t1"}]        # shared from the Library: that row must stay
    assert listed_phase() == [("doc_private", "shipped", 1)]
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    assert listed_phase() == ["draft"]          # being updated: its own row alone, not one the Library would ship
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert po.ship(db, pid, "approved")["phase"] == "building"     # its work started

    po.ship(db, pid, "shipped")
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    assign(monkeypatch, "other", pid, "ui")                 # waits behind the draft
    assert started == ["schema"]
    draft = plans.get(db, pid)["rev"]
    assert po.ship(db, pid, "approved")["phase"] == "paused"        # undone under the draft, which stays open
    assert plans.get(db, pid)["rev"] == draft and started == ["schema"]
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert started == ["schema", "ui"]


@pytest.mark.variant("milestone work on a card is the plan's work: running, it holds the plan in its session")
def test_a_running_milestone_task_counts_as_the_plans_work(db, session, monkeypatch):
    boss, started = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    db.add_autopilot("boss", enabled=False)
    db.set_milestones("boss", [("Schema", None, None)])
    asyncio.run(mcp_server.assign("developer", "work", milestone=1))    # queued behind the unbuilt plan
    po.link_session(db, pid, boss.id)                                   # this session's Build: it goes on its card
    assert started == ["work"]
    assert plans._board(db, plans.get(db, pid))[0].get("task_id") == db.list_tasks()[0].id
    refused(po.TASK_RUNNING, lambda: po.link_session(db, pid, "other"))
    po.ship(db, pid, "shipped")
    assert po.ship(db, pid, "approved")["phase"] == "building"


@pytest.mark.variant("already in this session, but at an older version: its supervisor must hear the text changed")
def test_a_link_that_brings_a_newer_version_tells_the_session_holding_the_plan(db, session, board):
    boss, _ = session
    pid = po.import_plan(db, DOC, {**VIEW, "rev": 2, "markdown": VIEW["markdown"] + "\n\nOlder."}, ownership("build"),
                         root_id=boss.id)
    for _ in range(2):      # a repeat says nothing again
        po.link_session(db, DOC, boss.id)
    assert "Older." not in plans.get(db, pid)["markdown"]
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND body LIKE '%Read it with read_plan%'",
                           (boss.id,)).fetchone()[0] == 1


@pytest.mark.variant("imported by the link: the work this session queued before it goes on its card too")
def test_a_milestone_task_queued_before_an_import_goes_on_its_card(db, session, board):
    boss, _ = session
    written_plan(db, boss)
    db.add_autopilot("boss", enabled=False)
    db.set_milestones("boss", [("Schema", None, None)])
    asyncio.run(mcp_server.assign("developer", "work", milestone=1))    # queued behind the unbuilt plan
    db.conn.execute("DELETE FROM plans")
    pid = po.link_session(db, DOC, boss.id)["plan_id"]
    assert plans._board(db, plans.get(db, pid))[0].get("task_id") == db.list_tasks()[0].id


@pytest.mark.parametrize("imported", [
    pytest.param(False, marks=pytest.mark.variant("a plan already here: its work started before the link was answered")),
    pytest.param(True, marks=pytest.mark.variant("a plan the link imports: its work started before the link was answered")),
])
def test_a_link_starts_its_work_only_once_its_reply_is_written(db, session, board, imported):
    boss, started = session
    pid = written_plan(db, boss)
    db.add_autopilot("boss", enabled=False)
    db.set_milestones("boss", [("Schema", None, None)])
    asyncio.run(mcp_server.assign("developer", "work", milestone=1))    # queued behind the unbuilt plan
    if imported:
        db.conn.execute("DELETE FROM plans")
    else:       # left by a daemon that died before an earlier reply
        db.conn.execute("INSERT INTO plan_reply_holds (plan_id, lease) VALUES (?, 'gone')", (pid,))
    daemon, replying = build_app(TOKEN), []

    async def transport(scope, receive, send):
        async def answer(message):
            if message["type"] == "http.response.body":
                replying.append(list(started))
            await send(message)

        await daemon(scope, receive, answer)

    with TestClient(transport, headers=AUTH) as client:
        got = client.post(f"/v1/plans/{DOC if imported else pid}/link", json={"session": "boss"})
    assert got.status_code == 200, got.text
    assert replying and not any(replying) and started == ["work"]


@pytest.mark.variant("an older record marks a shipped plan on its build claim alone, with no `moved`")
def test_a_plan_the_library_records_as_shipped_leaves_its_session_free(db, session, board):
    boss, _ = session
    supervisor(db, boss, "other")
    block = ownership("build")
    po.import_plan(db, DOC, VIEW, {**block, "build": {**block["build"], "state": "shipped"}}, root_id=boss.id)
    pid = written_plan(db, db.get_agent("other"))
    assert po.link_session(db, pid, boss.id)["session"] == boss.id


def test_a_sync_never_builds_a_plan_marked_shipped(db, session, library, monkeypatch):
    """Nobody pressed Build: a claim sent for it would also move it out of Shipped."""
    pid = approved_shared_plan(db, session[0])
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    mark = {"stage": "shipped", "by": {"id": "me", "name": "Me"}, "at": 1796009000}
    block = {**mine(ownership("take")), "moved": mark, "last_move": mark}
    po.apply_ownership(db, pid, block)
    monkeypatch.setattr(po, "share_repo_key", lambda *a, **k: None)
    library.clear()
    po.at_sync(db, pid, {"ownership": block})
    assert "build" not in [tail for _, tail, _ in library] and po.is_shipped(db, pid)


def test_linking_a_plan_approved_here_signs_it_before_the_claim(db, session, library, monkeypatch):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = approved_shared_plan(db, boss)
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    monkeypatch.setattr(po, "_account", lambda client=None, store=None: ("me", None))
    monkeypatch.setattr(po, "_detail", lambda doc_id, **kw: {})
    monkeypatch.setattr(po, "_content", lambda view: None)
    assert po.link_session(db, "doc", "other")["plan_id"] == pid    # the Library refuses an unsigned claim
    assert plans.get(db, pid)["root_id"] == "other"


@pytest.mark.variant("a never-shared plan with a private document id must not be sent to the Library")
def test_a_private_library_copy_leaves_a_plan_unshared(db, session, monkeypatch):
    """The background save gives an approved plan a private document: shipping and linking it, by
    either id, stay on this machine."""
    boss, _ = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (pid,))

    dto = plans.to_dto(db, plans.get(db, pid))
    assert (dto["shared"], dto["library_doc"]) == (False, "doc_private")     # the reader asks the Library about it
    assert po.ship(db, pid, "shipped")["phase"] == "shipped"
    monkeypatch.setattr(po, "_read_design", lambda *a, **kw: {})        # an undo asks whether the copy is marked too
    assert po.ship(db, "doc_private", "approved")["phase"] == "approved"
    assert po.link_session(db, pid, "other")["session"] == "other"
    assert po.link_session(db, "doc_private", boss.id)["plan_id"] == pid
    assert plans.get(db, pid)["root_id"] == boss.id


def saved_plan(db, root: Agent) -> str:
    """A never-shared plan whose private Library copy holds its approved version, as revision 7 there."""
    pid = written_plan(db, root)
    db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (pid,))
    latest = db.latest_plan_version(pid)
    db.conn.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev, local_version, remote_rev)"
                    " VALUES (?,'u_maya',?,?,7)", (pid, latest["rev"], latest["version"]))
    return pid


@pytest.mark.variant("the Library takes the mark on a never-shared plan's saved copy: the plan here has no share to follow it")
def test_a_mark_the_library_takes_on_a_private_copy_is_put_on_the_plan_here(db, session, monkeypatch):
    pid = saved_plan(db, session[0])
    marks = {"shipped": {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}, "approved": None}
    monkeypatch.setattr(po, "_server", lambda action, doc_id, body, **kw: {**ownership("take"), "moved": marks[body["to"]]})

    po.move(db, "doc_private", "shipped")
    assert plans.phase(db, pid) == "shipped"        # or the Inbox goes on asking "Ready to ship?"
    po.move(db, "doc_private", "approved")
    assert plans.phase(db, pid) == "approved"

    real_read = po._read_design
    # Undone from the plan's own card, which stands for the copy while it is shipped: the Library's mark goes
    # too, or the copy's card comes back as Shipped.
    library = {"moved": None}

    def server(action, doc_id, body, **kw):
        library["moved"] = marks[body["to"]]
        return {**ownership("take"), **library}

    monkeypatch.setattr(po, "_server", server)
    monkeypatch.setattr(po, "_read_design", lambda doc_id, **kw: {"ownership": {**ownership("take"), **library}})
    po.move(db, "doc_private", "shipped")
    assert po.ship(db, pid, "approved")["phase"] == "approved"
    assert library["moved"] is None

    # Under a draft opened since: undone too, with the draft left open.
    po.move(db, "doc_private", "shipped")
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    assert po.ship(db, pid, "approved")["phase"] != "shipped"
    assert library["moved"] is None and not po.is_shipped(db, pid)
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)

    def offline(*a, **kw):
        raise ServiceError("unavailable", "offline", 503)

    po.move(db, "doc_private", "shipped")
    monkeypatch.setattr(po, "_read_design", offline)
    refused("unavailable", lambda: po.ship(db, pid, "approved"))    # not said undone while the Library's mark may stand
    monkeypatch.setattr(po, "_read_design", real_read)
    for signed_out in (ad.SignedOut("not logged in"), ad.SignInUnconfirmed("needs renewing")):
        def no_sign_in(*a, _e=signed_out, **kw):
            raise _e
        monkeypatch.setattr(ad, "_call", no_sign_in)
        refused("not_entitled", lambda: po.ship(db, pid, "approved"))       # it would be back once signed in
    assert po.is_shipped(db, pid)


@pytest.mark.parametrize("shared, code", [
    pytest.param(False, po.NOT_SYNCED, id="saved-copy", marks=pytest.mark.variant(
        "the Library keeps the mark, which may by now be another device's: the person hears it, and undoes it")),
    pytest.param(True, "newer-copy", id="second-copy", marks=pytest.mark.variant(
        "the plan asked about is the copy that builds, the mark lands on the newest one")),
])
def test_a_version_approved_while_the_library_answers_is_not_the_one_marked(db, session, monkeypatch, shared, code):
    pid = saved_plan(db, session[0])
    if shared:
        _shared(db, pid, {})
    doc_id = db.conn.execute("SELECT doc_id FROM plan_shares").fetchone()[0] if shared else "doc_private"
    if code == "newer-copy":
        older = written_plan(db, supervisor(db, session[0], "other"), build=True)
        _shared(db, older, {"build": {"rev": 1}})
        db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (older,))
        db.conn.execute("UPDATE plans SET created_at=1 WHERE id=?", (older,))
        assert po._local(db, doc_id) == older
    library = []

    def server(action, doc, body, **kw):
        library.append(body["to"])
        if body["to"] == "shipped":
            with db.tx() as c:
                c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at)"
                          " SELECT plan_id, 2, rev+1, state, asked_by, asked_at, approved_at FROM plan_versions"
                          " WHERE plan_id=?", (pid,))
        mark = {"stage": body["to"], "by": {"id": "u_maya", "name": "Maya"}, "at": 100}
        return {"moved": mark if body["to"] == "shipped" else None, "last_move": mark}

    monkeypatch.setattr(po, "_server", server)
    if shared:
        po.move(db, doc_id, "shipped")
    else:
        refused(code, lambda: po.move(db, doc_id, "shipped", rev=7))
        assert library == ["shipped"]       # never taken back unasked
    assert db.latest_plan_version(pid)["version"] == 2 and not po.is_shipped(db, pid)
    if code == "newer-copy":        # version 2 is this copy's: the other one, at version 1, says nothing about it
        db.conn.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=? AND version=2", (pid,))
        again = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 200}
        monkeypatch.setattr(po, "_server", lambda *a, **kw: {"moved": again, "last_move": again})
        po.ship(db, pid, "shipped", version=2)
        assert po.is_shipped(db, pid)


@pytest.mark.variant("a draft opened while the Library answers leaves the version number as it was")
def test_a_draft_started_while_the_library_answers_is_not_marked_shipped(db, session, monkeypatch):
    pid = saved_plan(db, session[0])
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 100}

    def server(action, doc, body, **kw):
        plans.start_draft(db, pid, author=plan_docs.PERSON)
        return {**ownership("take"), "moved": mark, "last_move": mark}

    monkeypatch.setattr(po, "_server", server)
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped", rev=7))
    assert not po.is_shipped(db, pid)


@pytest.mark.variant("the Library may hold a revision this Mac never saved, which the mark would then be for")
def test_a_saved_copy_is_shipped_at_the_revision_saved_from_here(db, session, monkeypatch):
    pid = saved_plan(db, session[0])
    library = {"head": 7, "shipped": None}
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}

    def server(action, doc, body, **kw):
        if body["rev"] != library["head"]:
            raise ServiceError(po.CONFLICT, "not the newest revision", 409)
        library["shipped"] = body["rev"]
        return {**ownership("take"), "moved": mark, "last_move": mark}

    monkeypatch.setattr(po, "_server", server)
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped", rev=8))
    assert library["shipped"] is None and not po.is_shipped(db, pid)
    po.move(db, "doc_private", "shipped")
    assert library["shipped"] == 7 and po.is_shipped(db, pid)


@pytest.mark.variant("another process changes the plan between two of the reads made before the Library is asked")
@pytest.mark.parametrize("after, change", [
    ("_require_approved", lambda db, pid: plans.start_draft(db, pid, author=plan_docs.PERSON)),
    ("saved_rev", lambda db, pid: db.conn.execute(
        "INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at)"
        " SELECT plan_id, 2, rev, state, asked_by, asked_at, approved_at FROM plan_versions WHERE plan_id=?", (pid,))),
], ids=["draft-opened", "version-approved"])
def test_a_mark_is_checked_against_one_moment_of_the_plan(db, session, monkeypatch, after, change):
    pid = saved_plan(db, session[0])
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}
    monkeypatch.setattr(po, "_server", lambda *a, **kw: {**ownership("take"), "moved": mark, "last_move": mark})
    real = getattr(po, after)

    def then_changed(*a, **kw):
        got = real(*a, **kw)
        monkeypatch.setattr(po, after, real)
        change(DB(db.path), pid)
        return got

    monkeypatch.setattr(po, after, then_changed)
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped", rev=7))
    assert not po.is_shipped(db, pid)


@pytest.mark.variant("a copy linking the document while the Library answers was never checked for the mark")
def test_a_copy_linked_while_the_library_answers_is_not_marked_shipped(db, session, monkeypatch):
    pid = saved_plan(db, session[0])
    _shared(db, pid, {})
    doc_id = db.conn.execute("SELECT doc_id FROM plan_shares").fetchone()[0]
    newer = written_plan(db, supervisor(db, session[0], "other"))
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 100}

    def server(action, doc, body, **kw):
        _shared(db, newer, {})
        db.conn.execute("UPDATE plans SET library_doc_id=?, created_at=? WHERE id=?", (doc_id, time.time(), newer))
        return {"moved": mark, "last_move": mark}

    monkeypatch.setattr(po, "_server", server)
    po.move(db, doc_id, "shipped")
    assert not po.is_shipped(db, newer)


@pytest.mark.variant("there is no mark to take off a plan that isn't approved: the command line must say so")
def test_a_draft_is_not_unshipped(db, session):
    pid = written_plan(db, session[0])
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    refused("not_approved", lambda: po.ship(db, pid, "approved"))


@pytest.mark.variant("an undo pressed while the ship is unanswered would be written before it, and lost under it")
@pytest.mark.parametrize("undo", [lambda db, pid: po.ship(db, pid, "approved"),
                                  lambda db, pid: po.move(db, "doc_private", "approved")], ids=["plan", "copy"])
def test_an_undo_waits_for_the_ship_the_library_has_not_answered(db, session, monkeypatch, undo):
    pid = saved_plan(db, session[0])
    library = {"moved": None}
    meanwhile = []

    def server(action, doc, body, **kw):
        library["moved"] = body["to"] == "shipped" and {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"},
                                                        "at": 1} or None
        answer = {**ownership("take"), **library, "last_move": {"stage": body["to"]}}
        if body["to"] == "shipped" and not meanwhile:
            try:
                undo(db, pid)
            except ServiceError as e:
                meanwhile.append(e.code)
        return answer

    monkeypatch.setattr(po, "_server", server)
    monkeypatch.setattr(po, "_read_design", lambda doc_id, **kw: {"ownership": {**ownership("take"), **library}})
    po.move(db, "doc_private", "shipped")
    assert meanwhile == ["plan_busy"]
    assert bool(library["moved"]) == po.is_shipped(db, pid)        # both say the same
    undo(db, pid)
    assert library["moved"] is None and not po.is_shipped(db, pid)


@pytest.mark.variant("a newer copy linking the document appears, or the plan moves on, while an undo is unanswered")
@pytest.mark.parametrize("undo", [lambda db, pid: po.ship(db, pid, "approved"),
                                  lambda db, pid: po.move(db, "doc_private", "approved")], ids=["plan", "copy"])
def test_an_undo_is_written_on_the_copy_that_was_checked(db, session, monkeypatch, undo):
    pid = saved_plan(db, session[0])
    newer = written_plan(db, supervisor(db, session[0], "other"))
    po.ship(db, newer, "shipped")
    db.conn.execute("UPDATE plans SET created_at=1 WHERE id=?", (pid,))
    db.conn.execute("UPDATE plans SET created_at=2 WHERE id=?", (newer,))
    po._ship_here(db, pid, "shipped")
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}

    def server(action, doc, body, **kw):
        db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (newer,))
        return {**ownership("take"), "moved": None, "last_move": {"stage": "approved"}}

    monkeypatch.setattr(po, "_server", server)
    monkeypatch.setattr(po, "_read_design", lambda doc_id, **kw: {"ownership": {**ownership("take"), "moved": mark}})
    undo(db, pid)
    assert not po.is_shipped(db, pid) and po.is_shipped(db, newer)


@pytest.mark.variant("the session is locked, or the plan changes, while the Library answers: nothing is written here")
@pytest.mark.parametrize("change", [
    lambda db, pid, patch: patch.setattr(identity_lock, "locked_by", lambda agent_id: "another@example.com"),
    lambda db, pid, patch: db.conn.execute("UPDATE plan_versions SET state='building' WHERE plan_id=?", (pid,)),
], ids=["locked", "built"])
def test_a_mark_is_not_written_on_a_plan_that_is_no_longer_as_checked(db, session, monkeypatch, change):
    pid = saved_plan(db, session[0])
    mark = {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}

    def server(action, doc, body, **kw):
        change(db, pid, monkeypatch)
        return {**ownership("take"), "moved": mark, "last_move": mark}

    monkeypatch.setattr(po, "_server", server)
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped"))
    assert not po.is_shipped(db, pid)


@pytest.mark.variant("two copies here of one document: the row's button must name the plan its version is of")
def test_a_saved_copys_row_names_the_plan_whose_version_it_shows(db, session, monkeypatch):
    older = saved_plan(db, session[0])
    newer = written_plan(db, supervisor(db, session[0], "other"))
    db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (newer,))
    db.conn.execute("UPDATE plans SET created_at=1 WHERE id=?", (older,))
    db.conn.execute("UPDATE plan_versions SET version=2 WHERE plan_id=?", (newer,))
    db.conn.execute("UPDATE plans SET state='approved' WHERE id IN (?,?)", (older, newer))
    copy = {"doc_id": "doc_private", "kind": "design", "title": "Copy", "created_at": 1.0}
    monkeypatch.setattr(routes_read, "_own_docs", lambda *a, **k: [dict(copy)])
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
    row = next(d for d in docs if d["doc_id"] == "doc_private")
    assert row["plan_version"] == db.latest_plan_version(row["shown_plan_id"])["version"]
    # The Library's button acts on one of them, the newest: it isn't offered on a row that shows the other.
    db.conn.execute("UPDATE plans SET state='cancelled' WHERE id=?", (newer,))
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
    row = next(d for d in docs if d["doc_id"] == "doc_private")
    assert row["shown_plan_id"] == older and "copy_rev" not in row


@pytest.mark.variant("undoing the copy's mark never reached the checks a mark made here has")
@pytest.mark.parametrize("undo", [lambda db, pid: po.ship(db, pid, "approved"),
                                  lambda db, pid: po.move(db, "doc_private", "approved")], ids=["plan", "copy"])
def test_a_locked_sessions_plan_keeps_its_mark_there_and_here(db, session, monkeypatch, undo):
    pid = saved_plan(db, session[0])
    block = {**ownership("take"), "moved": {"stage": "shipped", "by": {"id": "u_maya", "name": "Maya"}, "at": 5}}
    asked = []
    monkeypatch.setattr(po, "_server", lambda action, doc_id, body, **kw: asked.append(body["to"]) or block)
    monkeypatch.setattr(po, "_read_design", lambda doc_id, **kw: {"ownership": block})
    po.move(db, "doc_private", "shipped", rev=7)
    monkeypatch.setattr(identity_lock, "locked_by", lambda agent_id: "another@example.com")
    refused("locked", lambda: undo(db, pid))
    monkeypatch.setattr(identity_lock, "locked_by", lambda agent_id: None)
    monkeypatch.setattr(visuals, "enabled", lambda: False)
    refused("not_enabled", lambda: undo(db, pid))
    assert asked == ["shipped"] and po.is_shipped(db, pid)


@pytest.mark.variant("the Library can't see a draft open on a never-shared plan, so it would ship the version it replaces")
def test_a_saved_copy_is_not_marked_shipped_while_its_plan_is_being_updated(db, session, monkeypatch):
    pid = saved_plan(db, session[0])
    asked = []
    monkeypatch.setattr(po, "_server", lambda *a, **kw: asked.append(a) or ownership("take"))
    rev = db.latest_plan_version(pid)["rev"]
    db.conn.execute("UPDATE plan_library_saves SET local_rev=? WHERE plan_id=?", (rev - 1, pid))
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped", rev=7))    # the copy is an older version
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped"))           # also when the request names none
    db.conn.execute("DELETE FROM plan_library_saves")       # nothing says which version the copy holds
    refused(po.NOT_SYNCED, lambda: po.move(db, "doc_private", "shipped", rev=7))
    assert not asked
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    refused("not_approved", lambda: po.move(db, "doc_private", "shipped"))
    assert not asked


@pytest.mark.parametrize("state", [
    pytest.param(None, id="another-sessions-copy", marks=pytest.mark.variant(
        "another session on this machine holds the copy: it moves, and is not imported a second time")),
    pytest.param("taken", id="taken-copy", marks=pytest.mark.variant(
        "the previous owner's machine links again: its taken copy comes back, not a second import")),
    pytest.param("as-built", id="revised-since-as-built", marks=pytest.mark.variant(
        "updated to as-built here, then revised and approved on another machine: the newer version can be linked")),
])
def test_linking_a_shared_plan_brings_the_copy_already_here(db, session, board, state):
    boss, _ = session
    supervisor(db, boss, "other")
    old = {**VIEW, "rev": 2, "markdown": VIEW["markdown"].replace("Presets per org", "Presets per team"),
           "decisions": [{**VIEW["decisions"][0], "votes": {"org": ["u_maya"]}}]}
    pid = po.import_plan(db, DOC, old, ownership("build"), root_id=boss.id)
    if state == "as-built":
        as_built(db, pid, library_rev=2)
    elif state:
        db.conn.execute("UPDATE plans SET state=? WHERE id=?", (state, pid))
    got = po.link_session(db, DOC, "other")
    assert (got["plan_id"], got["session"]) == (pid, "other")
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1
    assert (plans.get(db, pid)["root_id"], plans.get(db, pid)["state"]) == ("other", "approved")
    # The Library's newer text and what its author chose, adopted by the link, are what the app opens.
    assert plans.to_dto(db, plans.get(db, pid))["verdict"]["picks"] == {"d1": "repo"}
    assert "Presets per org" in visuals.page(db, pid, str(visuals.get(db, pid)["rev"])).read_text()


@pytest.mark.parametrize("copy, design, reads", [
    pytest.param("unsent", {"rev": 3}, 0, id="known-here", marks=pytest.mark.variant(
        "the as-built version isn't on the Library yet: refused before the Library is asked anything")),
    pytest.param("taken", {"rev": 4}, 1, id="unmarked", marks=pytest.mark.variant(
        "the Library may hold an as-built version with no mark: only the version here says what it is")),
    pytest.param(None, {"rev": 4, "as_built": True}, 1, id="no-copy-here", marks=pytest.mark.variant(
        "only the Library knows it is as built: nothing is claimed or imported")),
])
def test_a_shared_as_built_plan_is_never_linked(db, session, board, monkeypatch, copy, design, reads):
    boss, _ = session
    supervisor(db, boss, "other")
    if copy:
        pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
        as_built(db, pid, library_rev=None if copy == "unsent" else 4)
        if copy == "taken":
            db.conn.execute("UPDATE plans SET state='taken' WHERE id=?", (pid,))
    real = po._read_design
    monkeypatch.setattr(po, "_read_design", lambda *a, **kw: {**real(*a, **kw), **design})

    def held():
        return [tuple(r) for table in ("plans", "plan_versions", "plan_shares")
                for r in db.conn.execute(f"SELECT * FROM {table}")]

    before = held()
    refused("as_built", lambda: po.link_session(db, DOC, "other"))
    assert held() == before
    assert [method for method, _ in board.calls] == ["GET"] * reads


def test_a_link_that_cannot_write_the_new_page_keeps_the_old_ones(db, session, board, monkeypatch):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = po.import_plan(db, DOC, {**VIEW, "rev": 2, "markdown": VIEW["markdown"] + "\n\nOlder."}, ownership("build"),
                         root_id=boss.id)

    def disk_full(*a):
        raise OSError("No space left on device")

    monkeypatch.setattr(visuals, "_write_atomic", disk_full)
    with pytest.raises(OSError):
        po.link_session(db, DOC, "other")
    assert plans.get(db, pid)["root_id"] == boss.id
    assert "Older." in visuals.page(db, pid, "1").read_text()


def test_a_link_that_cannot_move_the_pages_moves_nothing_and_works_on_the_next_try(db, session, monkeypatch):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    rename = Path.rename

    def held_open(self, target):
        raise PermissionError("a page is open")

    monkeypatch.setattr(Path, "rename", held_open)
    refused("plan_pages", lambda: po.link_session(db, pid, "other"))
    assert plans.get(db, pid)["root_id"] == boss.id and visuals.page(db, pid, "1").is_file()
    monkeypatch.setattr(Path, "rename", rename)
    po.link_session(db, pid, "other")
    assert plans.get(db, pid)["root_id"] == "other" and visuals.page(db, pid, "1").is_file()


@pytest.mark.variant("a ship applied here while the link waits for its reply: the reply must not undo it")
def test_a_build_reply_older_than_a_ship_applied_meanwhile_is_not_kept(db, session, board, monkeypatch):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    real = po._server
    mark = {"stage": "shipped", "by": {"id": "u_priya", "name": "Priya"}, "at": 9_000_000_000}

    def shipped_before_the_reply_lands(*a, **kw):
        block = real(*a, **kw)
        po.apply_ownership(db, pid, {"moved": mark, "last_move": mark})
        return block

    monkeypatch.setattr(po, "_server", shipped_before_the_reply_lands)
    refused(po.CONFLICT, lambda: po.link_session(db, DOC, "other"))
    assert po.is_shipped(db, pid) and plans.get(db, pid)["root_id"] == boss.id


@pytest.mark.parametrize("meanwhile, code, left", [
    pytest.param("draft", po.NOT_APPROVED, [("boss", 2)], id="a-draft-was-opened"),
    pytest.param("planned", po.SESSION_HAS_PLAN, [("other", 1)], id="the-session-took-another-plan"),
    pytest.param("updated", "as_built", [("boss", 1)], id="it-was-updated-to-as-built"),
    pytest.param("unshared", po.CONFLICT, [("boss", 1)], id="sharing-stopped"),
    pytest.param("closed", po.NOT_FOUND, [("boss", 1)], id="the-session-closed"),
    pytest.param("closed-importing", po.NOT_FOUND, [], id="the-session-closed-before-an-import"),
    pytest.param("superseded", po.CONFLICT, [("boss", 1)], id="a-newer-version-was-approved"),
    pytest.param("detached", po.NOT_CLONED, [("boss", 1)], id="the-session-dropped-the-repository"),
    pytest.param("detached-importing", po.NOT_CLONED, [], id="the-session-dropped-the-repository-before-an-import"),
])
def test_a_link_checks_again_what_changed_during_the_claim(db, session, board, monkeypatch, meanwhile, code, left):
    boss, _ = session
    other = supervisor(db, boss, "other")
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id) if meanwhile in (
        "draft", "closed", "updated", "unshared", "detached",
        "superseded") else None
    real = po._server

    def while_claiming(*a, **kw):
        if meanwhile.startswith("closed"):
            db.conn.execute("UPDATE agents SET dismissed_at=? WHERE id='other'", (time.time(),))
        elif meanwhile == "superseded":
            db.conn.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=?", (VIEW["rev"] + 1, pid))
        elif meanwhile.startswith("detached"):
            monkeypatch.setattr(po, "_session_repos", lambda *_: ["/elsewhere"])
        elif meanwhile == "updated":
            as_built(db, pid)
        elif meanwhile == "unshared":
            db.conn.execute("DELETE FROM plan_shares WHERE plan_id=?", (pid,))
        elif pid:
            db.conn.execute("UPDATE plans SET rev=rev+1, state='open' WHERE id=?", (pid,))     # a draft opens
        else:
            written_plan(db, other)
        return real(*a, **kw)

    monkeypatch.setattr(po, "_server", while_claiming)
    with pytest.raises(ServiceError) as e:
        po.link_session(db, DOC, "other")
    assert e.value.code == code and e.value.message.endswith(po.CLAIM_KEPT)    # the claim stays: say so
    assert [tuple(r) for r in db.conn.execute("SELECT root_id, rev FROM plans")] == left


@pytest.mark.parametrize("shared, here", [
    pytest.param(True, False, id="shared"),
    pytest.param(False, True, id="never-shared", marks=pytest.mark.variant(
        "a plan already here moves without the Library: its repository is checked on its own path")),
    pytest.param(True, True, id="shared-copy-here", marks=pytest.mark.variant(
        "a shared plan with a copy here skips the checkout search: the copy's repository is checked")),
])
def test_a_link_into_a_session_of_another_repository_is_refused(db, session, board, tmp_path, shared, here):
    boss, _ = session
    path = str(tmp_path / "elsewhere")
    db.add_workspace(Workspace("ws2", path, "elsewhere", "main", "main", None, path, None, "brindle-ws2", time.time()))
    db.add_agent(Agent("elsewhere", "ws2", "supervisor", "claude", None, "interactive", "idle", "%5", None,
                       time.time(), headless=1))
    ref = DOC if shared else written_plan(db, boss)
    if shared and here:
        po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    refused(po.NOT_CLONED, lambda: po.link_session(db, ref, "elsewhere"))
    assert not [c for c in board.calls if c[0] == "POST"]       # nothing claimed


@pytest.mark.variant("the plan's repository is one the session has attached, not the one it runs in")
def test_a_shared_plan_of_an_attached_repository_is_imported_into_that_repository(db, session, board, tmp_path,
                                                                                 monkeypatch):
    boss, _ = session
    lib = str(tmp_path / "lib")
    (tmp_path / "lib").mkdir()
    monkeypatch.setattr(repos, "attached", lambda db_, root_id: [repos.Attached("lib", lib)])
    monkeypatch.setattr(po, "repo_key_of", lambda root, org, **kw: KEY if root == lib else None)
    pid = po.link_session(db, DOC, boss.id)["plan_id"]
    assert visuals.get(db, pid)["repo_root"] == lib


@pytest.mark.variant("the Library account signed in now isn't the one that holds the build")
def test_a_shared_plan_is_ready_to_ship_only_for_its_signed_in_owner(db, session, board, monkeypatch):
    boss, _ = session
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    reach_goal(db, "boss")
    signed_in = {"sub": "u_priya"}
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (signed_in["sub"], None))

    assert [i.plan_id for i in ship_ready(db)] == [pid]
    signed_in["sub"] = "u_sam"
    assert ship_ready(db) == []


@pytest.mark.variant("a version approved on the Library that this machine hasn't heard of")
def test_a_shared_plan_is_not_shipped_from_a_reminder_about_an_older_version(db, session, board, monkeypatch):
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=session[0].id)
    sent = []

    def library(method, path, body=None, **kw):     # it has a newer version: it refuses the older one's revision
        sent.append((method, path, body))
        return 409, {"error": "conflict", "error_description": "This plan has a newer version now."}
    monkeypatch.setattr(po, "_call", library)

    refused(po.CONFLICT, lambda: po.ship(db, pid, "shipped", version=2))    # not the one here: never asked
    assert sent == []
    refused(po.CONFLICT, lambda: po.ship(db, pid, "shipped", version=1))
    assert sent == [("POST", f"/analysis-docs/{DOC}/design/ownership/move", {"to": "shipped", "rev": VIEW["rev"]})]
    assert plans.phase(db, pid) == "building"


@pytest.mark.variant("a link stopped after the claim must finish on the next try, telling its supervisor once")
def test_a_link_that_failed_after_the_claim_finishes_on_the_next_one(db, session, board, monkeypatch):
    boss, _ = session
    real = po.import_plan

    def stops(*a, **kw):
        raise Crash

    monkeypatch.setattr(po, "import_plan", stops)
    with pytest.raises(Crash):
        po.link_session(db, DOC, boss.id)
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
    monkeypatch.setattr(po, "import_plan", real)
    dispatch = plans._dispatch_approved_tasks
    monkeypatch.setattr(plans, "_dispatch_approved_tasks", stops)     # and again, once the plan is in
    with pytest.raises(Crash):
        po.link_session(db, DOC, boss.id)
    monkeypatch.setattr(plans, "_dispatch_approved_tasks", dispatch)
    got = po.link_session(db, DOC, boss.id)
    assert plans.get(db, got["plan_id"])["root_id"] == boss.id
    assert [c for c in board.calls if c[0] == "POST"] == [("POST", f"/analysis-docs/{DOC}/design/ownership/build")] * 3
    # Its supervisor heard of the link, once.
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND body LIKE '%plan_worker=%'",
                           (boss.id,)).fetchone()[0] == 1


@pytest.mark.parametrize("caller, path, session_id, headers, status", [
    pytest.param("boss", "link", "boss", {}, 200, id="a-supervisor-into-its-own-session", marks=pytest.mark.variant(
        "the one agent request that must get through with no token")),
    pytest.param("boss", "link", "other", {}, 403, id="a-supervisor-into-another-session", marks=pytest.mark.variant(
        "a supervisor must not give a plan to a session other than its own")),
    pytest.param("worker", "link", "boss", {}, 403, id="a-worker", marks=pytest.mark.variant(
        "a worker must not link, even into its supervisor's session")),
    pytest.param("boss", "ship", "boss", {}, 403, id="shipping-is-the-persons", marks=pytest.mark.variant(
        "shipping is the person's move: an agent's no-token request to ship must be refused")),
    pytest.param("boss", "link", "boss", {"origin": "https://evil.example"}, 403, id="a-browser",
                 marks=pytest.mark.variant("the no-token door for an agent's link must still refuse a browser")),
])
def test_an_agent_may_only_link_as_a_supervisor_into_its_own_session(
        db, session, monkeypatch, caller, path, session_id, headers, status):
    boss, _ = session
    supervisor(db, boss, "other")
    db.add_agent(Agent("worker", boss.workspace_id, "developer", "claude", "boss", "async", "idle", "%4", None,
                       time.time(), headless=1))
    pid = written_plan(db, boss)
    monkeypatch.setattr(peer, "TCP_ONLY", False)
    monkeypatch.setattr(peer, "agent_caller", lambda pid: f"the caller runs under brindle agent {caller}")
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {caller})
    app = build_app(TOKEN)

    async def on_the_socket(scope, receive, send):
        await app({**scope, peer.PEER_PID: 4242}, receive, send)

    with TestClient(on_the_socket) as client:
        got = client.post(f"/v1/plans/{pid}/{path}", json={"session": session_id, "to": "shipped"}, headers=headers)
    assert got.status_code == status, got.text


@pytest.mark.parametrize("again", [
    pytest.param("recheck", marks=pytest.mark.variant("an old goal's checks run again after the link, through an audit")),
    pytest.param("reword", marks=pytest.mark.variant("setting the same milestones again records their results afresh")),
    pytest.param("handover", marks=pytest.mark.variant("a handover copies the finished goal into a new session")),
    pytest.param("upgrade", marks=pytest.mark.variant("a goal finished before brindle kept when, reopened by a merge")),
])
def test_a_goal_reached_before_the_link_does_not_make_the_plan_ready_to_ship(db, session, monkeypatch, again):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss, build=True)
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    holder = "other"
    db.add_autopilot("other", enabled=False)
    autopilot.set_goal(db, "other", "Earlier work", [("Delivered", "true", None)])
    reach_goal(db, "other")
    clock[0] += 60
    po.link_session(db, pid, "other")
    assert ship_ready(db) == []

    clock[0] += 60
    if again == "recheck":
        db.update_autopilot("other", state="auditing")
    elif again == "upgrade":
        db.set_mark("other", GOAL_REACHED_MARK, None)
        db._migrate()
        db.conn.execute("UPDATE autopilot SET state='running' WHERE root_id='other'")   # as pipeline.merge does
    elif again == "reword":
        autopilot.set_goal(db, "other", "Earlier work, reworded", [("Delivered", "true", None)])
    else:
        holder = "next"
        supervisor(db, boss, holder)
        db.add_autopilot(holder, enabled=False)
        with db.tx() as c:
            sessions._hand_over_goal(db, "other", holder)
            sessions._move_plan(c, pid, "other", holder)
    reach_goal(db, holder)
    assert ship_ready(db) == []

    autopilot.set_goal(db, holder, "This plan", [("Built", "true", None)])
    for m in db.milestones(holder):
        db.record_check(m.id, True, "ok")
    db.update_autopilot(holder, state="done")          # a goal with new work, reached since
    assert [i.plan_id for i in ship_ready(db)] == [pid]


@pytest.mark.parametrize("how", [
    pytest.param("handed_over", marks=pytest.mark.variant(
        "an unfinished goal handed to a session whose own goal is done must not count as reached before")),
    pytest.param("replaced", marks=pytest.mark.variant(
        "an unrelated new goal may reuse a finished one's milestone word for word")),
])
def test_a_goal_reached_since_the_build_began_makes_the_plan_ready_to_ship(db, session, how):
    boss, _ = session
    supervisor(db, boss, "other")
    db.add_autopilot("other", enabled=False)
    same = [("Tests pass", "true", None)]
    autopilot.set_goal(db, "other", "Earlier work", same)
    reach_goal(db, "other")
    # Windows' clock can read the same for the goal and the link: put the goal clearly before.
    db.conn.execute("UPDATE agent_marks SET value=value-1 WHERE kind=?", (GOAL_REACHED_MARK,))
    pid = written_plan(db, boss, build=True)
    if how == "replaced":
        po.link_session(db, pid, "other")
        autopilot.set_goal(db, "other", "This plan", same, replace=True)
    else:
        db.add_autopilot("boss", enabled=False)
        autopilot.set_goal(db, "boss", "This plan", [("Built", "true", None)])
        with db.tx() as c:
            sessions._hand_over_goal(db, "boss", "other")
            sessions._move_plan(c, pid, "boss", "other")
    assert ship_ready(db) == []
    reach_goal(db, "other")
    assert [i.plan_id for i in ship_ready(db)] == [pid]


def test_ready_to_ship_lists_what_is_left_and_not_yet_lasts_until_a_merge(db, session, monkeypatch):
    pid = written_plan(db, session[0], build=True)
    for card in ("schema", "ui"):
        assign(monkeypatch, "boss", pid, card)

    def ready():
        return ship_ready(db)

    def merge(card):
        db.update_task(task_of(db, pid, card), state="merged")

    built, board_of = [], plans._board
    monkeypatch.setattr(plans, "_board", lambda *a: built.append(a) or board_of(*a))
    assert ready() == [] and not built                 # no goal reached, cards unmerged: ruled out without a board
    monkeypatch.setattr(plans, "_board", board_of)
    reach_goal(db, "boss")                             # the goal is reached with nothing merged
    (item,) = ready()
    assert (item.plan_id, item.merged, item.total, item.not_done) == (pid, 0, 2, ["Schema", "UI"])
    assert item.plan_version == 1

    inbox.dismiss_item(db, item.to_json())             # Not yet
    assert ready() == []
    merge("schema")
    assert [(i.merged, i.not_done) for i in ready()] == [(1, ["UI"])]

    # A newer version approved since: the reminder's button no longer means it, and it isn't built.
    db.conn.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at)"
                    " VALUES (?,2,1,'approved','person',0,0)", (pid,))
    refused(po.CONFLICT, lambda: po.ship(db, pid, "shipped", version=1))
    assert ready() == [] and not po.is_shipped(db, pid)
    db.conn.execute("DELETE FROM plan_versions WHERE plan_id=? AND version=2", (pid,))

    db.update_autopilot("boss", state="running")       # no reached goal: every card merged is enough
    assert ready() == []
    merge("ui")
    assert [(i.merged, i.not_done) for i in ready()] == [(2, [])]
    po.ship(db, pid, "shipped", version=1)
    assert ready() == []


@pytest.mark.variant("two cards of one title: the one merges and the other opens again, so the titles left are the same")
def test_not_yet_goes_by_the_cards_left_not_their_titles(db, session, monkeypatch):
    for card in CARDS:
        monkeypatch.setitem(card, "title", "Same")
    pid = written_plan(db, session[0], build=True)
    for card in ("schema", "ui"):
        assign(monkeypatch, "boss", pid, card)
    reach_goal(db, "boss")
    db.update_task(task_of(db, pid, "schema"), state="merged")
    (item,) = ship_ready(db)
    inbox.dismiss_item(db, item.to_json())
    assert ship_ready(db) == []
    db.update_task(task_of(db, pid, "schema"), state="started")
    db.update_task(task_of(db, pid, "ui"), state="merged")
    assert [i.not_done for i in ship_ready(db)] == [["Same"]]


@pytest.mark.parametrize("target", [
    pytest.param("boss", marks=pytest.mark.variant(
        "already in this session, so nothing moves: its supervisor must still be told the build began")),
    pytest.param("other", marks=pytest.mark.variant("the message that moves the plan carries them too")),
])
def test_a_link_that_starts_the_build_sends_the_comments_a_build_would(db, session, target):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "lede"}, "Name the owner.")
    po.link_session(db, pid, target)
    po.link_session(db, pid, target)        # again: sent once
    told = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (target,))]
    assert sum("Name the owner." in body for body in told) == 1


def test_a_link_never_replaces_a_newer_version_the_library_has_not_got(db, session, board):
    """Version 2 was approved and is building here before the Library heard of it."""
    boss, _ = session
    supervisor(db, boss, "other")
    pid = po.import_plan(db, DOC, {**VIEW, "markdown": VIEW["markdown"] + "\n\nNewer."}, ownership("build"),
                         root_id=boss.id)
    db.conn.execute("UPDATE plan_versions SET library_rev=NULL WHERE plan_id=?", (pid,))
    refused(po.CONFLICT, lambda: po.link_session(db, DOC, "other"))
    assert "Newer." in plans.get(db, pid)["markdown"] and plans.get(db, pid)["root_id"] == boss.id
    assert "POST" not in [method for method, _ in board.calls]


@pytest.mark.parametrize("adopted, number", [
    pytest.param({"version": 8, "rev": 4, "state": "approved"}, 8, id="listed"),
    pytest.param({"version": 7, "rev": 4, "state": "withdrawn"}, 8, id="asked again after a withdrawal"),
])
@pytest.mark.variant("an imported copy never came back from anyone: only its origin says the Library numbers it")
def test_imported_and_adopted_plans_keep_library_approval_numbers(db, session, board, monkeypatch, adopted, number):
    """Issue #858: imported/adopted copies keep the Library's approval number above 1 and full Library history."""
    boss, _ = session
    supervisor(db, boss, "other")
    versions_v6 = [
        {"version": 1, "rev": 1, "state": "archived"},
        {"version": 6, "rev": 3, "state": "approved"},
    ]
    view_v6 = {**VIEW, "rev": 3, "versions": versions_v6, "latest_version": 6}
    pid = po.import_plan(db, DOC, view_v6, ownership("build"), root_id=boss.id)
    assert db.latest_plan_version(pid)["version"] == 6
    built = db.conn.execute(
        "SELECT version FROM plan_history_events WHERE plan_id=? AND kind='built'", (pid,)).fetchone()
    assert built["version"] == 6

    monkeypatch.setattr(routes_read, "own_scope", lambda repo: {"id": "u_priya"})
    [listed] = routes_read._with_plan_repos(db, [{"doc_id": DOC, "latest_version": 6}], None)
    assert listed["kind"] == "design"
    assert "local_versions" not in listed

    versions_v8 = [*versions_v6, adopted]
    board.rev = 4
    real = po._read_design
    monkeypatch.setattr(po, "_read_design", lambda *a, **kw: {**real(*a, **kw), "versions": versions_v8,
                                                                "latest_version": 8,
                                                                "markdown": VIEW["markdown"] + "\n\nRevised."})
    po.link_session(db, DOC, "other")
    saved = [(v["version"], v["state"], v["library_rev"]) for v in db.plan_versions(pid)]
    assert saved == [(6, "archived", 3), (number, "building", 4)]

    # A newer Library freeze on an imported copy keeps the Library's approval number.
    import json

    versions_v10 = [*versions_v8, {"version": 10, "rev": 5, "state": "asking"}]
    cur = plan_docs.revision(db, pid, 2)
    with db.tx() as c:
        c.execute("UPDATE plans SET state='open', rev=3 WHERE id=?", (pid,))
        c.execute("UPDATE plan_shares SET remote_rev=5, local_rev=3, review=? WHERE plan_id=?",
                  (json.dumps({"draft": {"frozen": 5}, "versions": versions_v10}), pid))
        plan_docs.insert_revision(c, pid, 3, cur["author"], cur["source"], cur["lede"], cur["sections"],
                                  cur["markdown"], cur["decisions"], cur["split"], cur["ask"], [], time.time(),
                                  title=cur.get("title"))
    assert plans.record_library_freeze(db, pid, plan_docs.PERSON) == "asked"
    assert db.latest_plan_version(pid)["version"] == 10
