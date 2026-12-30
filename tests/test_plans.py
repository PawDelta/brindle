"""Planning docs (brindle.plans): made only when the person asks, assign
queued behind an open plan through the real dispatch, and only the person
approves or redirects."""

import asyncio
import json
import multiprocessing
import sqlite3
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from brindle import agents, bus, mcp_server, plans, tasks, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import holds
from brindle.daemon.app import build_app
from brindle.db import DB, PERSON_SENDER, Agent, Workspace
from brindle.service.errors import ServiceError
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixtures
from test_pro_remote_learning import login_as
from plan_drafts import waiting_draft

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
APP_CONNECTED = holds.app_connected
PLAN = "# Org presets\n\nOne page.\n\n## Goal\n\nPresets per org.\n\n```\n## not a section\n```\n\n## Split\n\nTwo workers."
DECISIONS = [{"id": "d1", "title": "Where presets live", "mine": "org",
              "options": [{"id": "org", "label": "Org policy"}, {"id": "repo", "label": "A file in each repo"}]}]


@pytest.fixture
def session(db, tmp_path, monkeypatch):
    """A supervisor whose workers are recorded, not launched: assign runs the
    real queue and start (tasks.*), and agents.delegate makes the worker row."""
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(holds, "app_connected", lambda: True)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    ws = Workspace("ws1", str(tmp_path), "main", "main", "main", None, str(tmp_path), None, "brindle-ws1", time.time())
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, time.time(),
                 headless=1)
    db.add_agent(boss)
    started: list[str] = []

    def delegate(db_, caller, caller_ws, profile, task, mode, **kw):
        worker = Agent(f"w{len(started) + 1}", caller_ws.id, profile, "claude", caller.id, mode, "processing",
                       "%9", None, time.time())
        db_.add_agent(worker)
        started.append(task)
        return worker, caller_ws

    monkeypatch.setattr(agents, "delegate", delegate)
    return boss, started


@pytest.fixture
def git_session(db, session, repo):
    boss, _ = session
    db.conn.execute("UPDATE workspaces SET path=?, repo_root=? WHERE id=?",
                    (str(repo), str(repo), boss.workspace_id))
    return session


def work(db) -> dict:
    """assign's arguments for the plan's own work, a milestone of the session's goal: an open plan holds only that."""
    db.add_autopilot("boss", enabled=False)
    if not db.milestones("boss"):
        db.set_milestones("boss", [("Org presets", "true", None)])
    return {"milestone": 1}


def messages(db) -> list[str]:
    return [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id='boss' ORDER BY id")]


def _serve_connected_app(pipe):
    """A separate daemon: only its event handler sees the app connection."""
    from brindle.daemon import peer

    app = build_app(TOKEN)

    async def unix_app(scope, receive, send):
        if scope["type"] == "http":
            scope[peer.PEER_PID] = 310
        await app(scope, receive, send)

    feed = SimpleNamespace(start=lambda: [{"ready": True}], tick=lambda now: [], agent_behind=False)
    with patch("brindle.daemon.events.Feed", return_value=feed), TestClient(unix_app) as client:
        with client.websocket_connect("/v1/events") as ws:
            ws.send_text(TOKEN)
            ws.receive_json()
            pipe.send("ready")
            while (request := pipe.recv()) is not None:
                response = client.post(request)
                pipe.send((response.status_code, response.json()))
        pipe.send(client.post("/v1/holds/app").json())


@pytest.fixture
def connected_app(session, monkeypatch):
    """Keep the HTTP transport fake, but cross a real daemon process boundary."""
    ctx = multiprocessing.get_context("spawn")
    caller, daemon = ctx.Pipe()
    process = ctx.Process(target=_serve_connected_app, args=(daemon,))
    process.start()
    daemon.close()

    class Connection:
        def __init__(self, *args):
            pass

        def request(self, method, path, body, headers):
            caller.send(path)

        def getresponse(self):
            status, data = caller.recv()
            return SimpleNamespace(status=status, read=lambda: json.dumps(data).encode())

        def close(self):
            pass

    try:
        assert caller.recv() == "ready"
        # Every client connects through daemon_connection: a Unix socket, or TCP on Windows.
        monkeypatch.setattr(holds, "daemon_connection", lambda seconds: Connection())
        monkeypatch.setattr(holds, "app_connected", APP_CONNECTED)
        yield
        caller.send(None)
        assert caller.recv() == {"connected": False}
    finally:
        process.terminate()
        process.join()
        caller.close()
        daemon.close()


def test_plan_board_links_dispatch_and_reads_recorded_checks(db, session, monkeypatch):
    from dataclasses import replace
    from brindle import gates

    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    check = "uv run pytest tests/test_presets.py -q"
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "schema", "title": "Schema", "test": check},
        {"id": "ui", "title": "UI", "test": "npx vitest run presets"},
    ], plan_id=waiting_draft(db)).split()[2]
    with monkeypatch.context() as transport:
        transport.setattr(mcp_server._Request, "answer", mcp_server._Request.cancel)
        asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    cancelled = db.list_tasks()[0]
    assert cancelled.state == "cancelled"
    link_plan = mcp_server._Request.link_plan

    def competing_assignment(req, *args):
        result = link_plan(req, *args)
        # Another request claims the cancelled card after our precheck,
        # before our enqueue's atomic claim. Both dispatch through the real queue.
        with monkeypatch.context() as inner:
            inner.setattr(mcp_server._Request, "link_plan", link_plan)
            asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
        return result

    with monkeypatch.context() as race:
        race.setattr(mcp_server._Request, "link_plan", competing_assignment)
        asyncio.run(mcp_server.assign("developer", "competing schema request", plan_worker=f"{pid}:schema"))
    assert plans._board(db, plans.get(db, pid))[0]["task_id"] != cancelled.id
    asyncio.run(mcp_server.handoff("developer", "UI", plan_worker=f"{pid}:ui"))
    board = lambda: plans._board(db, plans.get(db, pid))  # noqa: E731
    first, second = board()
    assert first["task_id"] != second["task_id"]
    assert [(w["state"], w["test_state"]) for w in board()] == [("queued", "not run")] * 2
    asyncio.run(mcp_server.assign("developer", "a second trigger", plan_worker=f"{pid}:schema"))
    assert len(db.list_tasks()) == 4 and started == []
    # A different session cannot attach its task to this board.
    with monkeypatch.context() as identity:
        identity.setattr("brindle.autopilot.root_of", lambda db_, aid: "other")
        asyncio.run(mcp_server.assign("developer", "foreign", plan_worker=f"{pid}:schema"))
    assert len(db.list_tasks()) == 4
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    first, second = board()
    assert len(started) == 2
    assert first["agent_id"] == db.get_task(first["task_id"]).agent_id
    assert first["state"] == second["state"] == "working"
    # Shared to the Library, the plan's doc carries the board's states (what Building is read from).
    _shared(db, pid, {})
    assert plans.doc_tasks(db, "doc") == [{"id": "schema", "title": "Schema", "state": "working"},
                                          {"id": "ui", "title": "UI", "state": "working"}]
    assert plans.doc_tasks(db, "another doc") is None
    asyncio.run(mcp_server.assign("developer", "duplicate while working", plan_worker=f"{pid}:schema"))
    assert len(db.list_tasks()) == 4 and len(started) == 2
    ws = replace(db.get_workspace(boss.workspace_id), id="worker-ws", name="worker")
    db.add_workspace(ws)
    db.update_agent(first["agent_id"], workspace_id=ws.id)
    sha, outcome = ["pass"], [True]
    monkeypatch.setattr(gates, "head", lambda ws_: sha[0])
    monkeypatch.setattr(gates.git, "out", lambda *a, **kw: f"tree-{sha[0]}")
    monkeypatch.setattr(gates.git, "dirty_files", lambda path: [])
    monkeypatch.setattr(gates, "_scoped", lambda ws_, cmd, diff, sha=None, worker=False: cmd)
    run_queued = gates._run_queued
    monkeypatch.setattr(gates, "_run_queued", lambda *a, **kw: (outcome[0], "recorded output"))

    def inconclusive():
        with monkeypatch.context() as execution:
            execution.setattr(gates, "_run_queued", run_queued)
            execution.setattr(gates, "_run_once", lambda *a, **kw: (False, gates.autopilot.TIMED_OUT))
            execution.setattr(gates, "_concurrency", lambda ws_: 1)
            assert gates.timed_out(gates.run_checked(db, ws, check, {}, 30, full=True)[1])

    sha[0] = "inconclusive-first"
    inconclusive()
    assert board()[0]["test_state"] == "not run"
    sha[0] = "pass"
    gates.run_checked(db, ws, "unrelated", {}, 30, full=True)
    assert board()[0]["test_state"] == "not run"
    gates.run_checked(db, ws, check, {}, 30, full=True)
    assert board()[0]["test_state"] == "passing"
    sha[0] = "inconclusive-after-pass"
    inconclusive()
    assert board()[0]["test_state"] == "passing"
    sha[0], outcome[0] = "fail", False
    gates.run_checked(db, ws, check, {}, 30, full=True)
    assert board()[0]["test_state"] == "failing"
    db.update_agent(first["agent_id"], pipeline="reviewing", result="previous report")
    assert board()[0]["state"] == "in review"
    db.update_agent(first["agent_id"], pipeline="fixing")
    assert board()[0]["state"] == "working"
    sha[0], outcome[0] = "fixed", True
    gates.run_checked(db, ws, check, {}, 30, full=True)
    assert board()[0]["test_state"] == "passing"
    db.set_milestones(boss.id, [("UI", second["test"], None)])
    db.set_task_milestone(second["task_id"], "UI")
    db.record_check(db.milestones(boss.id)[0].id, True, "passed", "sha")
    db.update_task(first["task_id"], state="merged")
    assert [(w["state"], w["test_state"]) for w in board()] == [
        ("merged", "passing"), ("working", "passing")]
    db.delete_workspace(ws.id)
    assert (board()[0]["state"], board()[0]["test_state"]) == ("merged", "passing")


def test_approved_plan_goes_to_the_library(db, session, tmp_path, monkeypatch, backend, fixed_identity):
    """The approved plan is sent to the library, and a failed upload never undoes the approval."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth, credentials

    boss, _ = session
    backend.docs, backend.switches = [], {"store": "on", "assist": "on"}
    backend.routes["POST /analysis-docs"] = lambda form, headers: (
        (backend.docs.append(dict(form)), (500, {"id": "d1"}))[1])
    backend.routes["GET /me/analysis-docs/settings"] = lambda f, h: (200, {"switches": backend.switches})
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=("analysis_docs",))
    up = ad.AnalysisDocs(str(tmp_path), client=auth.Client(None, backend), store=store,
                         key_store=credentials.FileStore(tmp_path / "pro", account="learning-keys"),
                         identity=lambda: "a" * 40, notice=lambda t: None, start_thread=False)
    monkeypatch.setattr(ad, "_instances", {str(tmp_path): up})

    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    split = [{"id": "w1", "title": "Schema", "files": ["src/brindle/db.py"], "test": "tests/test_x.py::test_a"},
             {"id": "w2", "title": "UI", "after": ["w1"]}]
    pid = mcp_server.propose_plan(PLAN, DECISIONS, split, plan_id=waiting_draft(db)).split()[2]
    with pytest.raises(ServiceError) as bad:        # a list isn't an option: refused, not a crash
        plans.decide(db, pid, 1, False, picks={"d1": ["repo"]}, approval=PERSON_IN_APP)
    assert bad.value.code == "invalid"
    out = plans.decide(db, pid, 1, True, picks={"d1": "repo"},
                       comments=[{"section": "s1", "text": "Keep it small."}], approval=PERSON_IN_APP,
                       then_build=True)
    assert up.flush()
    [sent] = backend.docs                         # exactly one attempt, whatever the answer
    assert plans.get(db, pid)["state"] == "approved" and out["state"] == "approved"
    assert sent["source"] == {"kind": "goal", "ref": pid, "session": "boss"}
    md = sent["files"][0]["md"]
    assert PLAN in md and "A file in each repo" in md and "Keep it small." in md
    assert "after: w1" in md and "src/brindle/db.py" in md and "tests/test_x.py::test_a" in md


def test_assign_queues_behind_open_plan_until_the_person_approves(db, session, monkeypatch):
    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    # The reader's optional data: the restated ask, each option's trade-offs and files, each worker's files and test.
    cards = [{**DECISIONS[0], "options": [{**DECISIONS[0]["options"][0], "pros": ["One place", " "],
                                           "cons": ["Admins only"], "touches": ["src/brindle/pro/policy.py"]},
                                          DECISIONS[0]["options"][1]]}]
    out = mcp_server.propose_plan(PLAN, cards, [{"id": "w1", "title": "Schema", "files": ["src/brindle/db.py"],
                                                 "test": "tests/test_presets.py::test_schema"}],
                                  ask="Admins set presets once for their whole org.", plan_id=waiting_draft(db))
    pid = out.split()[2]
    assert plans.sections(PLAN)[1][0]["title"] == "Goal" and len(plans.sections(PLAN)[1]) == 2

    reply = asyncio.run(mcp_server.assign("developer", "build the preset schema", **work(db)))
    assert "behind plan" in reply and started == []
    assert tasks.sweep(db) == 0 and started == []      # nothing wakes a held task

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        got = client.get(f"/v1/plans/{pid}").json()
        assert got["queued"] == 1 and [s["id"] for s in got["sections"]][:2] == ["s1", "s2"]
        rows = {v["id"]: v for v in client.get(f"/v1/sessions/{boss.id}/visuals").json()}
        assert rows[pid]["holding"] == 1
        assert got["ask"] == "Admins set presets once for their whole org."
        org, repo = got["decisions"][0]["options"]
        assert (org["pros"], org["cons"], org["touches"]) == (["One place"], ["Admins only"],
                                                               ["src/brindle/pro/policy.py"])
        assert (repo["pros"], repo["touches"]) == ([], [])
        stored = plans._board(db, plans.get(db, pid))[0]
        assert (stored["files"], stored["test"]) == (["src/brindle/db.py"], "tests/test_presets.py::test_schema")
        assert got["split"] == []
        # Redirect: the person's pick and comments (on a section, the ask, a decision) reach the supervisor.
        r = client.post(f"/v1/plans/{pid}/decide", json={
            "rev": 1, "approved": False, "picks": {"d1": "repo"},
            "comments": [{"section": "s1", "text": "Repo file first; org policy later."},
                         {"section": "ask", "text": "Teams, not the whole org."},
                         {"section": "decision:d1", "text": "Policy needs Pro."}]})
        assert r.json()["state"] == "redirected", r.json()
        said = messages(db)[-1]
        assert "chose repo" in said and "Repo file first" in said
        assert 'On "What I understood (your restated ask)": Teams' in said
        assert 'On "Decision d1 (Where presets live)": Policy needs Pro.' in said
        assert started == [] and tasks.sweep(db) == 0

        # The revision the redirect asked for spends its grant: none is left to hold a later visual back.
        mcp_server.propose_plan(PLAN + "\n\nRevised.", DECISIONS, plan_id=pid)
        assert db.conn.execute("SELECT COUNT(*) FROM visual_scoped_grants WHERE root_id='boss' AND remaining>0"
                               ).fetchone()[0] == 0

        assert client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": True}).status_code == 409

        # An approval that fails before its message is queued starts nothing,
        # even with a sweep (another connection) running meanwhile, and leaves the plan open.
        queue, other, swept = plans._queue_message, DB(), []

        def fail(c, root, text, *, plan_id, sender_id=None):
            swept.append(tasks.sweep(other))
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(plans, "_queue_message", fail)
        with pytest.raises(sqlite3.OperationalError):
            plans.decide(db, pid, 2, True, approval=PERSON_IN_APP)
        assert swept == [0] and started == [] and plans.get(db, pid)["state"] == "open"
        monkeypatch.setattr(plans, "_queue_message", queue)

        assert client.post(f"/v1/plans/{pid}/decide", json={"rev": 2, "approved": True}).json()["state"] == "approved"
        assert started == ["build the preset schema"]
        # A second approval (another window, a double click) and a sweep start nothing more.
        assert client.post(f"/v1/plans/{pid}/decide", json={"rev": 2, "approved": True}).status_code == 409
        assert tasks.sweep(db) == 0 and started == ["build the preset schema"]


@pytest.mark.parametrize("accept", [
    pytest.param(False, marks=pytest.mark.variant(
        "No must start the task queued behind the offer; the other offer tests answer with nothing queued")),
    pytest.param("legacy", marks=pytest.mark.variant(
        "an upgraded row: the retired analysis-doc offer's 'accepted' must neither hold work nor allow a plan")),
])
def test_big_goal_offers_a_planning_doc(accept, db, session, monkeypatch, connected_app):
    """A big goal offers to plan it first. While that is open, assign queues;
    Yes grants the plan and keeps the task queued until the plan is approved,
    No starts it. An accepted analysis-doc offer from before does neither."""
    from brindle import autopilot
    from brindle.service import inbox

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    db.add_autopilot("boss")
    grants = lambda: [r["scope"] for r in db.conn.execute(  # noqa: E731
        "SELECT scope FROM visual_scoped_grants WHERE root_id='boss' AND remaining > 0")]
    milestones = [{"title": f"M{i}", "check": "true"} for i in range(5)]
    if accept == "legacy":
        db.update_autopilot("boss", goal="Org presets")
        with db.tx() as c:
            c.execute("INSERT INTO goal_doc_requests (root_id, requested, offer) VALUES ('boss', 1, 'accepted')")
        mcp_server.set_goal("Org presets", milestones)     # the same goal: no new offer
        assert not [i for i in inbox.items(db, None) if i.kind == "plan_offer"]
        asyncio.run(mcp_server.assign("developer", "build the preset schema"))
        assert started == ["build the preset schema"] and grants() == []
        with pytest.raises(ToolError):
            mcp_server.propose_plan(PLAN)
        return

    mcp_server.set_goal("Org presets", milestones)
    [offer] = [i for i in inbox.items(db, None) if i.kind == "plan_offer"]
    assert (offer.root_id, offer.request_id) == ("boss", plans.open_offer_id(db.get_autopilot("boss").plan_offer))
    assert [m.title for m in offer.plan_offer.milestones] == [m["title"] for m in milestones]

    asyncio.run(mcp_server.assign("developer", "build the preset schema"))
    assert [t.task_text for t in db.list_tasks(state="pending")] == ["build the preset schema"]
    assert tasks.sweep(db) == 0 and started == []
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        answer = {"root": "boss", "offer": offer.request_id, "accept": accept}
        assert client.post("/v1/goal/plan-offer", json=answer).status_code == 200
        first = messages(db)
        answer_mail, = db.conn.execute(
            "SELECT i.id, i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id WHERE p.plan_id IS NULL")
        assert answer_mail["sender_id"] == PERSON_SENDER
        assert any(e["payload"] == {"message_id": answer_mail["id"], "sender_id": PERSON_SENDER}
                   for e in bus.tail(db, kinds=("message.queued",), root_id=boss.id))
        assert client.post("/v1/goal/plan-offer", json=answer).status_code == 409   # answered once
        assert not [i for i in inbox.items(db, None) if i.kind == "plan_offer"]
        assert first and messages(db) == first  # a stale answer never queues a second decision
        if not accept:
            assert started == ["build the preset schema"] and grants() == []
            return
        assert grants() == ["plan"]
        assert tasks.sweep(db) == 0 and started == []       # Yes: it waits for the plan now
        pid = mcp_server.propose_plan(PLAN).split()[2]      # the Yes is the person's ask
        assert started == [] and plans.holding(db, "boss")["id"] == pid
        assert client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": True}).json()["state"] == "approved"
    assert started == ["build the preset schema"]


@pytest.mark.parametrize("answer, goal_first, assigned_first", [
    pytest.param({"option": "build"}, True, False, marks=pytest.mark.variant(
        "the ordinary approval: goal first, then an approving option starts the plan")),
    pytest.param({"option": "build"}, False, False, marks=pytest.mark.variant(
        "the design is approved before the session has a goal: the goal that follows claims it")),
    pytest.param({"option": "build"}, True, True, marks=pytest.mark.variant(
        "review: approving a design after work was assigned must still record approval independently of offer suppression")),
    pytest.param({"option": "back"}, True, False, marks=pytest.mark.variant(
        "a redirect option ('Go back and revise') is not an approval, whatever its words: the offer must still open")),
    pytest.param({"option": "build", "note": "change the split first"}, True, False, marks=pytest.mark.variant(
        "an approving option with a redirect note is not an approval: the offer must still open")),
])
def test_approved_design_counts_as_the_plan(answer, goal_first, assigned_first, db, session, monkeypatch):
    from brindle import autopilot, visuals
    from brindle.service import inbox

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    db.add_autopilot("boss")
    with db.tx() as c:
        visual_offers._grant(c, "boss")
    if goal_first:      # goal A starts small, so it has no offer yet; its design is approved while it runs
        mcp_server.set_goal("Org presets", [{"title": "M0", "check": "true"}])
    monkeypatch.setattr(agents, "send_message", lambda *a, **k: None)
    if assigned_first:
        asyncio.run(mcp_server.assign("developer", "start the schema"))
        assert started == ["start the schema"]
    shown = visuals.publish(db, boss, "Build plan", "<p>design</p>", "Build it?",
                            [{"id": "build", "label": "Build", "approves": True},
                             {"id": "back", "label": "Go back and revise"}])
    visuals.answer(db, shown["id"], 1, **answer)

    mcp_server.set_goal("Org presets", [{"title": f"M{i}", "check": "true"} for i in range(5)])
    assert visuals.has_approved_design(db, "boss", "Org presets") is (answer == {"option": "build"})
    offers = [i for i in inbox.items(db, None) if i.kind == "plan_offer"]
    asyncio.run(mcp_server.assign("developer", "build the preset schema"))
    if answer == {"option": "build"}:
        expected = ["start the schema", "build the preset schema"] if assigned_first else ["build the preset schema"]
        assert offers == [] and started == expected and plans.holding(db, "boss") is None
        # The approval belonged to that goal: a later, unrelated goal gets the normal offer.
        mcp_server.set_goal("Billing export", [{"title": f"B{i}", "check": "true"} for i in range(5)], new_goal=True)
        assert [i for i in inbox.items(db, None) if i.kind == "plan_offer"]
    else:
        assert len(offers) == 1 and started == []


@pytest.mark.variant("review: a design approved after the session moved on belongs to the goal it was shown for")
def test_approval_stays_with_the_goal_the_design_was_shown_for(db, session, monkeypatch):
    from brindle import autopilot, visuals
    from brindle.service import inbox

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    monkeypatch.setattr(agents, "send_message", lambda *a, **k: None)
    db.add_autopilot("boss")
    with db.tx() as c:
        visual_offers._grant(c, "boss")
    mcp_server.set_goal("Org presets", [{"title": "A", "check": "true"}])
    shown = visuals.publish(db, boss, "Build plan", "<p>design</p>", "Build it?",
                            [{"id": "build", "label": "Build", "approves": True}, {"id": "back", "label": "Back"}])
    mcp_server.set_goal("Billing export", [{"title": "B", "check": "true"}])
    visuals.answer(db, shown["id"], 1, option="build")        # A's design, answered while B is the goal
    mcp_server.set_goal("Billing export", [{"title": f"B{i}", "check": "true"} for i in range(5)])
    assert [i for i in inbox.items(db, None) if i.kind == "plan_offer"]


@pytest.mark.parametrize("delivered", [
    False,
    pytest.param(True, marks=pytest.mark.variant(
        "a delivery that succeeds after the offer opened must release the held worker")),
])
@pytest.mark.variant("review: a delivery that fails after a goal claimed the approval must still undo the answer")
def test_failed_answer_delivery_leaves_no_approval_behind(delivered, db, session, monkeypatch):
    from brindle import autopilot, visuals

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    with db.tx() as c:
        visual_offers._grant(c, "boss")
    db.add_autopilot("boss")
    shown = visuals.publish(db, boss, "Build plan", "<p>design</p>", "Build it?",
                            [{"id": "build", "label": "Build", "approves": True}, {"id": "back", "label": "Back"}])

    def fail(*a, **k):      # a big goal and an assign arrive while the answer is being delivered
        monkeypatch.setattr(agents, "send_message", lambda *a, **k: None)   # starting a task also messages
        mcp_server.set_goal("Org presets", [{"title": f"M{i}", "check": "true"} for i in range(5)])
        asyncio.run(mcp_server.assign("developer", "build the preset schema"))
        if not delivered:
            raise RuntimeError("not delivered")
    monkeypatch.setattr(agents, "send_message", fail)
    if delivered:
        visuals.answer(db, shown["id"], 1, option="build")
        assert plans.holding(db, "boss") is None and started == ["build the preset schema"]
        return
    with pytest.raises(RuntimeError):
        visuals.answer(db, shown["id"], 1, option="build")
    assert visuals.get(db, shown["id"])["answer"] is None
    assert not visuals.has_approved_design(db, "boss", "Org presets")
    assert started == [] and plans.holding(db, "boss") is not None      # the undelivered answer exempted nothing


@pytest.mark.variant("review: the answer is delivered between the offer's evaluation and its insertion")
def test_approval_delivered_while_the_offer_is_being_opened(db, session, monkeypatch):
    from brindle import autopilot, visuals
    from brindle.db import DB as DBClass

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    monkeypatch.setattr(agents, "send_message", lambda *a, **k: None)
    db.add_autopilot("boss")
    with db.tx() as c:
        visual_offers._grant(c, "boss")
    shown = visuals.publish(db, boss, "Build plan", "<p>design</p>", "Build it?",
                            [{"id": "build", "label": "Build", "approves": True}, {"id": "back", "label": "Back"}])
    real = DBClass.open_plan_offer

    def late(self, *args):      # the approval lands after the evaluation saw none, before the offer is written
        visuals.answer(db, shown["id"], 1, option="build")
        return real(self, *args)
    monkeypatch.setattr(DBClass, "open_plan_offer", late)
    mcp_server.set_goal("Org presets", [{"title": f"M{i}", "check": "true"} for i in range(5)])
    assert visuals.get(db, shown["id"])["answer"] is not None
    asyncio.run(mcp_server.assign("developer", "build the preset schema"))
    assert plans.holding(db, "boss") is None and started == ["build the preset schema"]


@pytest.mark.parametrize("how", [
    pytest.param("declined", marks=pytest.mark.variant(
        "the owner's reported case: declined, then the goal grew and was asked again")),
    pytest.param("approved", marks=pytest.mark.variant("an offer accepted and its plan approved: asked once as well")),
    pytest.param("direct", marks=pytest.mark.variant(
        "a small goal never offered, then a plan the person asked for and approved, then the goal grows")),
])
def test_answered_plan_offer_is_not_asked_again_as_the_goal_grows(how, db, session, monkeypatch):
    """Owner report: every set_goal that reworded the goal and added milestones
    asked again after the person had answered or approved a plan. The same
    session's goal, however it is reworded and grown, is offered once and its
    assignments start; an unrelated goal is asked afresh."""
    from brindle import autopilot
    from brindle.service import inbox

    boss, started = session
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    db.add_autopilot("boss")
    offers = lambda: [i for i in inbox.items(db, None) if i.kind == "plan_offer"]  # noqa: E731
    items = lambda n, p="M": [{"title": f"{p}{i}", "check": "true"} for i in range(n)]  # noqa: E731
    if how == "direct":
        mcp_server.set_goal("Org presets", items(2))
        assert offers() == []
        visual_offers.person_spoke(db, boss, "Make a planning doc.")
    else:
        mcp_server.set_goal("Org presets", items(5))
        [offer] = offers()
        plans.answer_offer(db, "boss", offer.request_id, how == "approved")
        assert offers() == []
    if how != "declined":
        pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)

    mcp_server.set_goal("Organization-wide presets and their admin screens", items(8))
    mcp_server.set_goal("Presets: admin screens and audit log", items(9))
    assert offers() == [] and not plans.open_offer_id(db.get_autopilot("boss").plan_offer)
    assert plans.holding(db, "boss") is None
    asyncio.run(mcp_server.assign("developer", "build the preset schema"))
    assert started == ["build the preset schema"]

    mcp_server.set_goal("Rewrite the installer", items(4, "N"), new_goal=True)
    assert len(offers()) == 1                                # an unrelated goal may be asked once


@pytest.mark.variant("reported stall: a terminal-only session's workers held by an offer nobody can answer (review 0.6.3, finding 3)")
def test_plan_offer_without_app(db, session, monkeypatch):
    from brindle import autopilot

    boss, started = session
    monkeypatch.setattr(holds, "app_connected", APP_CONNECTED)
    monkeypatch.setattr(autopilot, "_commit", lambda ws, tracked_only=False: "abc123")
    db.add_autopilot(boss.id)
    mcp_server.set_goal("Org presets", [{"title": f"M{i}", "check": "true"} for i in range(5)])
    asyncio.run(mcp_server.assign("developer", "build the preset schema"))
    assert started == ["build the preset schema"]
    assert db.get_autopilot(boss.id).plan_offer is None
    assert plans.holding(db, boss.id) is None


def test_a_failed_verdict_leaves_nothing_behind_and_a_failed_push_loses_nothing(db, session, monkeypatch):
    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, DECISIONS, plan_id=waiting_draft(db)).split()[2]
    asyncio.run(mcp_server.assign("developer", "build the preset schema", **work(db)))
    before = messages(db)
    redirect ={"comments": [{"section": "s1", "text": "Repo file first."}], "approval": PERSON_IN_APP}
    grants = lambda: [r["remaining"] for r in db.conn.execute("SELECT remaining FROM visual_scoped_grants")]  # noqa: E731

    # One failure inside the verdict's transaction: none of it lands, and the
    # same process can decide again at once.
    queue = plans._queue_message

    def locked(c, root, text, *, plan_id, sender_id=None):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(plans, "_queue_message", locked)
    with pytest.raises(sqlite3.OperationalError):
        plans.decide(db, pid, 1, False, **redirect)
    assert plans.get(db, pid)["state"] == "open" and plans.get(db, pid)["visual"]["answer"] is None
    assert grants() == [0] and messages(db) == before
    monkeypatch.setattr(plans, "_queue_message", queue)

    # The push to the supervisor's terminal failing after it doesn't undo the verdict: the message stays queued.
    def unreachable(db_, agent_id):
        raise agents.AgentError("not running")
    monkeypatch.setattr(agents, "flush", unreachable)
    assert plans.decide(db, pid, 1, False, **redirect)["state"] == "redirected"
    assert plans.get(db, pid)["visual"]["answer"]["option"] == "redirect" and grants() == [0]
    [verdict] = messages(db)[len(before):]
    assert "Repo file first." in verdict
    with pytest.raises(ServiceError, match="already decided"):
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)

    mcp_server.propose_plan(PLAN + "\n\nRevised.", DECISIONS, plan_id=pid)
    assert plans.decide(db, pid, 2, True, approval=PERSON_IN_APP, then_build=True)["state"] == "approved"
    assert started == ["build the preset schema"]
    rows = db.conn.execute("SELECT i.id, i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id "
                           "WHERE i.agent_id=? AND p.plan_id=? ORDER BY i.id", (boss.id, pid)).fetchall()
    assert [row["sender_id"] for row in rows] == [None, PERSON_SENDER, PERSON_SENDER, PERSON_SENDER]
    events = bus.tail(db, kinds=("message.queued",), root_id=boss.id)
    senders = {e["payload"]["message_id"]: e["payload"]["sender_id"] for e in events}
    assert [senders[row["id"]] for row in rows] == [row["sender_id"] for row in rows]


def test_an_empty_redirect_lands_and_says_nothing_was_written(db, session):
    visual_offers.person_spoke(db, session[0], "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, DECISIONS, plan_id=waiting_draft(db)).split()[2]
    before = messages(db)

    assert plans.decide(db, pid, 1, False, approval=PERSON_IN_APP)["state"] == "redirected"
    [said] = messages(db)[len(before):]
    assert plans.SENT_BACK_BLANK in said


def test_design_doc_round_trip_comment_reply_and_next_revision(db, session):
    from brindle import plan_docs

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    sections = [{"id": "goal", "title": "Goal", "markdown": "Presets per org."},
                {"id": "flow", "title": "Flow", "kind": "mermaid", "markdown": "graph TD; A-->B"}]
    pid = mcp_server.propose_plan("# Org presets", DECISIONS, sections=sections, plan_id=waiting_draft(db)).split()[2]
    assert [s["kind"] for s in plan_docs.revision(db, pid)["sections"]][:2] == ["markdown", "mermaid"]

    before = messages(db)
    tid = plan_docs.comment(db, pid, 1, {"kind": "text", "section": "goal", "quote": "per org"}, "Which orgs?")
    sid = plan_docs.suggest(db, pid, 1, "goal", 0, "Presets", "Rules", "clearer")
    plans.decide(db, pid, 1, False, approval=PERSON_IN_APP)
    [msg] = messages(db)[len(before):]                     # one message for the batch, naming the thread
    assert f"[thread #{tid}]" in msg and "Which orgs?" in msg

    def thread():
        return next(t for t in plan_docs.fields(db, plans.get(db, pid))["threads"] if t["id"] == tid)

    with pytest.raises(ServiceError) as denied:
        plans.reply(db, boss, pid, tid, "All of them.", resolve=True)
    assert denied.value.code == "forbidden"
    after_refusal = thread()
    assert after_refusal["status"] == "open" and not after_refusal["replies"]

    mcp_server.reply_plan_thread(pid, tid, "All of them.")
    with pytest.raises(ServiceError) as denied:
        plan_docs.resolve(db, pid, tid, author=plan_docs.SUPERVISOR)
    assert denied.value.code == "forbidden"
    after_reply = thread()
    assert after_reply["status"] == "open" and after_reply["replies"][0]["author"] == plan_docs.SUPERVISOR

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(f"/v1/plans/{pid}/threads/{sid}/resolve").status_code == 400
        response = client.post(f"/v1/plans/{pid}/threads/{tid}/resolve")
    assert response.status_code == 200
    assert thread()["status"] == "resolved"

    sections[0]["markdown"] = "Presets per org, all orgs."
    assert mcp_server.propose_plan("# Org presets", DECISIONS, sections=sections, plan_id=pid).split()[3] == "r2"
    assert plans.get(db, pid)["state"] == "open"


def test_edits_revise_the_named_section_and_keep_the_rest(db, session):
    from brindle import plan_docs

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    sections = [{"id": "goals", "title": "Goals", "markdown": "Presets per org."},
                {"id": "risks", "title": "Risks", "markdown": "Few."}]
    pid = mcp_server.propose_plan("# Org presets", DECISIONS, sections=sections, plan_id=waiting_draft(db)).split()[2]
    before = plan_docs.revision(db, pid)

    reply = mcp_server.propose_plan(
        plan_id=pid, edits=[{"op": "replace", "id": "goals", "markdown": "Presets for every org."}])

    after = plan_docs.revision(db, pid)
    was, now = ({s["id"]: s["markdown"] for s in r["sections"]} for r in (before, after))
    assert reply.split()[3] == "r2" and now == {**was, "goals": "Presets for every org."}
    assert (after["lede"], after["decisions"]) == (before["lede"], before["decisions"])

    # A section the plan doesn't have refuses the whole edit: nothing is published.
    with pytest.raises(ToolError):
        mcp_server.propose_plan(plan_id=pid, edits=[{"op": "replace", "id": "risks", "markdown": "None."},
                                                    {"op": "remove", "id": "nope"}])
    assert plan_docs.revision(db, pid)["rev"] == 2


@pytest.mark.parametrize("edit", [
    {"op": "add", "title": "Rollout", "markdown": "Org by org."},
    {"op": "lede"},
], ids=["an add with no id", "a lede with no markdown"])
def test_an_edit_missing_what_its_op_needs_is_refused_and_the_plan_stays(db, session, edit):
    from brindle import plan_docs, visuals

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    sections = [{"id": "goals", "title": "Goals", "markdown": "Presets per org."},
                {"id": "risks", "title": "Risks", "markdown": "Few."}]
    pid = plans.propose(db, boss, "# Org presets", DECISIONS, sections=sections, plan_id=waiting_draft(db))["id"]
    before = plan_docs.revision(db, pid), visuals.get(db, pid)["title"]

    with pytest.raises(ServiceError) as refused:
        plans.edit(db, boss, pid, [edit])

    assert refused.value.code == "invalid"
    assert (plan_docs.revision(db, pid), visuals.get(db, pid)["title"]) == before


@pytest.mark.parametrize("lede, title, edit, renamed", [
    pytest.param("# Org presets", None, {"op": "lede", "markdown": ""}, "Org presets", marks=pytest.mark.variant(
        "clearing the lede took away the heading the title came from, and the plan was renamed")),
    pytest.param("One page.", "Presets plan", {"op": "replace", "id": "goals", "markdown": "Presets for every org."},
                 "Presets plan", marks=pytest.mark.variant(
                     "a title passed, not written as a heading, was lost on an edit that never touched the lede")),
    pytest.param("# Org presets", "Presets plan", {"op": "lede", "markdown": "# Team presets"}, "Team presets",
                 marks=pytest.mark.variant("keeping the title must not stop a new lede heading renaming the plan")),
    pytest.param("# Org presets", None, {"op": "lede", "markdown": "  # Team presets"}, "Team presets",
                 marks=pytest.mark.variant("a heading indented by up to three spaces is still the lede's heading")),
], ids=["its lede is cleared", "its title was passed, not a heading", "its lede gets a new heading",
        "its lede gets an indented heading"])
def test_an_edit_keeps_the_plans_title_unless_it_gives_one(db, session, lede, title, edit, renamed):
    from brindle import plan_docs, visuals

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, lede, title=title,
                        sections=[{"id": "goals", "title": "Goals", "markdown": "Presets per org."}], plan_id=waiting_draft(db))["id"]

    plans.edit(db, boss, pid, [edit])

    assert (visuals.get(db, pid)["title"], plan_docs.revision(db, pid)["title"]) == (renamed, renamed)


def test_a_section_edit_never_overwrites_a_revision_published_after_its_read(db, session, monkeypatch):
    from brindle import plan_docs

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    sections = [{"id": "goals", "title": "Goals", "markdown": "Presets per org."},
                {"id": "risks", "title": "Risks", "markdown": "Few."}]
    pid = plans.propose(db, boss, "# Org presets", sections=sections, plan_id=waiting_draft(db))["id"]
    apply = plans._apply_edits

    def another_edit_lands(*args):
        # Between this edit's read of the plan and its write, another edit of another section publishes.
        monkeypatch.setattr(plans, "_apply_edits", apply)
        plans.edit(db, boss, pid, [{"op": "replace", "id": "risks", "markdown": "Many."}])
        return apply(*args)

    monkeypatch.setattr(plans, "_apply_edits", another_edit_lands)
    with pytest.raises(ServiceError) as refused:
        plans.edit(db, boss, pid, [{"op": "replace", "id": "goals", "markdown": "Presets for every org."}])

    assert refused.value.code == "stale"
    now = {s["id"]: s["markdown"] for s in plan_docs.revision(db, pid)["sections"]}
    assert (now["goals"], now["risks"]) == ("Presets per org.", "Many.")


@pytest.mark.variant("an ask passed empty was taken as not passed, and the old ask stayed")
def test_an_edit_with_an_empty_ask_clears_the_plans_ask(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Org presets", ask="Admins set presets once.",
                        sections=[{"id": "goals", "title": "Goals", "markdown": "Presets per org."}], plan_id=waiting_draft(db))["id"]

    plans.edit(db, boss, pid, [{"op": "replace", "id": "goals", "markdown": "Presets for every org."}], ask="")

    assert plans.get(db, pid)["ask"] is None


@pytest.mark.variant("text that escapes to several times its size made a plan within the limit too big to publish")
def test_a_plan_within_the_markdown_limit_is_published_however_much_its_page_escapes_it(db, session):
    from html.parser import HTMLParser

    from brindle import plan_docs

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    # Quotes and ampersands are what escaping every character HTML could read grows most.
    body = ('"&' * plan_docs.MAX_SECTION)[:plan_docs.MAX_SECTION - 1]
    count = plans.MAX_MARKDOWN // plan_docs.MAX_SECTION - 1
    sections = [{"id": f"s{n}", "title": f"Part {n}", "markdown": body} for n in range(count)]

    p = plans.propose(db, boss, "# Org presets", title="Presets", sections=sections, plan_id=waiting_draft(db))

    assert [s["markdown"] for s in plan_docs.revision(db, p["id"])["sections"]][:count] == [body] * count

    # The page still shows the text as text, whatever markup it holds.
    text = "a <b>tag</b> &amp; </pre> & < 1 &#60; <!-- x --> \"q\""

    class Pre(HTMLParser):
        got, inside = "", False

        def handle_starttag(self, tag, attrs):
            self.inside = self.inside or tag == "pre"

        def handle_endtag(self, tag):
            self.inside = self.inside and tag != "pre"

        def handle_data(self, data):
            self.got += data if self.inside else ""

    parser = Pre(convert_charrefs=True)
    parser.feed(plans._page("Presets", text))
    parser.close()
    assert parser.got == text


def asked(db, pid, client=None, store=None):
    """The person asks for approval of the plan's draft, if one is open: a draft is quiet (no
    gate, no reviewer asked) until they do, and the reviewers named on it are asked now (through
    ``client``/``store``, the test's Library). Returns the plan."""
    from brindle.pro import shared_docs

    p = plans.get(db, pid)
    if p["state"] in ("open", "redirected") and plans.is_quiet(db, pid):
        plans.ask_for_approval(db, pid, p["rev"], approval=PERSON_IN_APP)
    if client is not None:
        shared_docs.send_wanted_reviewers(db, pid, client=client, store=store)
    return plans.get(db, pid)


def _shared(db, pid, review, local_rev=1, remote_rev=1):
    """A plan as a sync leaves it: linked to the Library, with its last review state, and
    asked for approval (its review is under way)."""
    review = {"policy_reviewers": [], **review} if review else review   # the Library always sends the list
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review) VALUES (?,'doc','me',?,?,?)"
                  " ON CONFLICT(plan_id) DO UPDATE SET remote_rev=excluded.remote_rev, local_rev=excluded.local_rev,"
                  " review=excluded.review", (pid, remote_rev, local_rev, json.dumps(review)))
        c.execute("UPDATE plans SET library_doc_id='doc' WHERE id=?", (pid,))     # the share's link names it
    asked(db, pid)


def _signed_off(*subs, rev=1):
    return [{"sub": s, "rev": rev, "at": 5.0} for s in subs]


TWO = [{"sub": "a", "required": True}, {"sub": "b", "required": True}, {"sub": "c", "required": False}]
ONE = [{"sub": "a", "required": True}]
RULE = {"org_id": "org_1", "policy": "staff", "name": "Staff sign-off", "approvals": 1, "on_list": ["a"], "met_by": ["a"],
        "status": "met"}


@pytest.fixture
def library(monkeypatch):
    from brindle.pro import shared_docs

    monkeypatch.setattr(shared_docs, "sync", lambda db, plan_id: {})
    return shared_docs


@pytest.mark.parametrize("review, local_rev, teammate, state, signed", [
    pytest.param({"rev": 1, "reviewers": TWO, "sign_offs": _signed_off("a", "b")}, 1, None, "ready", (2, 2), id="all-signed",
                 marks=pytest.mark.variant("every required reviewer on a plain list (no rules) has signed: the gate opens at 2 of 2")),
    pytest.param({"rev": 1, "reviewers": TWO, "sign_offs": _signed_off("a", "c")}, 1, None, "waiting", (1, 2), id="optional-doesnt-count",
                 marks=pytest.mark.variant("an optional reviewer's sign-off must not stand in for a missing required one")),
    pytest.param({"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a"),
                  "policy_reviewers": [RULE, {**RULE, "policy": "security", "name": "Security"}]},
                 1, None, "ready", (1, 1), id="one-sign-off-meets-every-rule"),
    pytest.param({"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a"),
                  "policy_reviewers": [{**RULE, "on_list": [], "met_by": [], "status": "waiting"}]},
                 1, None, "waiting", (1, 2), id="a-rule-nobody-met",
                 marks=pytest.mark.variant("a rule nobody on its list has met holds the gate even though the required list is signed")),
    pytest.param({"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a", rev=0)}, 1, None, "waiting", (0, 1),
                 id="sign-off-on-an-older-revision",
                 marks=pytest.mark.variant("a stale sign-off must never open the gate on text the reviewer hasn't read")),
    pytest.param({"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a")}, 0, None, "waiting", (0, 1), id="revision-not-sent-yet"),
    pytest.param({"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a")}, 1, "a", "changes_requested", (0, 1), id="changes-after-sign-off",
                 marks=pytest.mark.variant("a reviewer who signed and then asked for changes closes the gate they had signed")),
    pytest.param({"rev": 1, "reviewers": [], "sign_offs": _signed_off("a"), "policy_reviewers": [{**RULE, "on_list": []}]},
                 1, "a", "changes_requested", (0, 1), id="changes-from-a-signer-only-a-rule-counts"),
    pytest.param({}, 1, None, "waiting", (0, 0), id="library-not-heard-from",
                 marks=pytest.mark.variant("no review data from the Library at all must wait, not read as nobody required")),
    pytest.param({"rev": 1, "reviewers": [], "policy_reviewers": ["unreadable"]}, 1, None, "waiting", (0, 0), id="unreadable-rule"),
])
def test_required_reviewers_gate(db, session, library, monkeypatch, review, local_rev, teammate, state, signed):
    from brindle import plan_docs

    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    _shared(db, pid, review, local_rev=local_rev)
    if teammate:
        plan_docs.comment(db, pid, 1, {"kind": "section", "section": "s1"}, "Not like this.",
                          author=plan_docs.TEAMMATE + teammate)
    gate = plans.to_dto(db, plans.get(db, pid))["gate"]
    assert (gate["state"], (gate["signed"], gate["required"])) == (state, signed)
    if teammate:                                                    # the person it waits on is named
        assert any(r["sub"] == teammate or teammate in r["changes_by"] for r in gate["reviewers"])
    if state == "ready":
        # All signed, and still only the approval starts it: losing the app can't skip that step.
        monkeypatch.setattr(holds, "app_connected", lambda: False)
        asyncio.run(mcp_server.assign("developer", "build it", **work(db)))
        assert started == [] and tasks.sweep(db) == 0 and started == []
        assert plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)["state"] == "approved"
        assert started == ["build it"]
        assert plans.gate(db, plans.get(db, pid))["state"] == "closed"
        return
    # Refused outright, even with no app connected: teammates sign off from their own machines.
    monkeypatch.setattr(holds, "app_connected", lambda: False)
    asyncio.run(mcp_server.assign("developer", "build it", **work(db)))
    assert db.list_tasks() == [] and started == []
    before = messages(db)
    if state == "waiting" and local_rev == 1 and review.get("reviewers") and not review.get("policy_reviewers"):
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
        assert plans.gate(db, plans.get(db, pid))["approval_held"] and started == []
        return
    with pytest.raises(ServiceError) as e:
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    assert e.value.code == "gate_closed" and plans.get(db, pid)["state"] == "open" and messages(db) == before


def test_required_reviewers_request_changes_blocks_and_building_closes_the_review(db, session, library):
    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    _shared(db, pid, {"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a")})
    asyncio.run(mcp_server.assign("developer", "queued before it was blocked", **work(db)))

    # Request changes works with reviewers still out, and holds the build whatever was signed.
    assert plans.decide(db, pid, 1, False, note="Rework it.", approval=PERSON_IN_APP)["state"] == "redirected"
    assert plans.gate(db, plans.get(db, pid))["state"] == "changes_requested"
    assert tasks.sweep(db) == 0 and started == []

    # The new revision needs its own sign-off, which the earlier one doesn't carry over to.
    mcp_server.propose_plan(PLAN + "\n\nRevised.", plan_id=pid)
    _shared(db, pid, {"rev": 2, "reviewers": ONE, "sign_offs": _signed_off("a", rev=1)}, local_rev=2, remote_rev=2)
    assert plans.gate(db, plans.get(db, pid))["state"] == "waiting"
    _shared(db, pid, {"rev": 2, "reviewers": ONE, "sign_offs": _signed_off("a", rev=2)}, local_rev=2, remote_rev=2)
    assert plans.decide(db, pid, 2, True, approval=PERSON_IN_APP, then_build=True)["state"] == "approved"
    assert started == ["queued before it was blocked"]

    assert plans.gate(db, plans.get(db, pid))["state"] == "closed"
    for attempt in (lambda: library.set_reviewers(db, pid, ONE), lambda: library.sign_off(db, pid, 2)):
        with pytest.raises(ServiceError) as e:
            attempt()
        assert e.value.code == "review_closed"


@pytest.mark.parametrize("reviewers", [
    pytest.param(ONE, marks=pytest.mark.variant(
        "a cached required list that is fully signed still can't open the gate while the Library is unreachable")),
    pytest.param([], marks=pytest.mark.variant(
        "an empty cached list can't prove nobody was added since: a first required reviewer may be waiting remotely")),
])
def test_required_reviewers_approval_needs_the_library(db, session, library, monkeypatch, reviewers):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    _shared(db, pid, {"rev": 1, "reviewers": reviewers, "sign_offs": _signed_off("a")})

    def offline(db_, plan_id):
        raise RuntimeError("the Library can't be reached")
    monkeypatch.setattr(library, "sync", offline)
    with pytest.raises(ServiceError) as e:
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    assert e.value.code == "gate_unverified" and plans.get(db, pid)["state"] == "open"


NO_REVIEW = {"rev": 1, "reviewers": [], "policy_reviewers": [], "sign_offs": []}


@pytest.fixture
def outage(db, session, monkeypatch):
    """A plan shared with no required reviewers, a task queued behind it, and a
    Library that is down until ``down`` is cleared and then answers ``view``."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth, license, shared_docs

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    _shared(db, pid, NO_REVIEW)
    shared_docs._remember(db, pid, NO_REVIEW)
    asyncio.run(mcp_server.assign("developer", "build it", **work(db)))
    line = SimpleNamespace(pid=pid, view=NO_REVIEW, signed_in="me", calls=[], down=auth.TransportError("no route to 10.0.0.1"),
                           patch=monkeypatch, real_sync=shared_docs.sync)

    def sync(db_, plan_id, **kw):
        if line.down:
            raise line.down
        shared_docs._remember(db_, plan_id, line.view)
        return {}

    def api(method, path, body=None, **kw):
        if line.down:
            raise line.down
        line.calls.append((method, path))
        return {"scope": {"kind": "user", "id": "me"}, "scopes": [{"kind": "user", "id": "me"}, {"kind": "group", "id": "t_1"}]}

    monkeypatch.setattr(shared_docs, "sync", sync)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(ad, "api", api)
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(sub=line.signed_in, org_id="org_1", in_grace=False,
                                                                         features=frozenset((ad.FEATURE, shared_docs.TEAM_FEATURE))))
    return line


def _approve(app, line):
    return app.post(f"/v1/plans/{line.pid}/decide", json={"rev": 1, "approved": True})


def _refused_approval(app, line, reason):
    """Approve while the Library is down: refused in plain words, and nothing starts."""
    error = _approve(app, line).json()["error"]
    assert (error["code"], error["reason"]) == ("gate_unverified", reason)
    assert error["message"] and str(line.down) not in error["message"]      # the failure's own words stay out
    return app.get(f"/v1/plans/{line.pid}").json()


def _unshares(db):
    return [r["doc_id"] for r in db.conn.execute("SELECT doc_id FROM plan_unshares")]


def _approves_by_itself(db, app, line, started):
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth, shared_docs

    for down, reason in [(auth.AuthError("token rejected", code="invalid_grant", revoked=True), "sign_in"),
                         (ad.Refused("kms said no", 503, "key_unavailable"), "key_unavailable"),
                         (ad.Refused("boom", 500), "library_error"),
                         (line.down, "offline")]:
        line.down = down
        held = _refused_approval(app, line, reason)["gate"]["unconfirmed"]
        assert held["reason"] == reason and held["approval_held"] and started == []

    assert shared_docs.sync_open(db) == 0 and started == []     # still down: nothing moves
    line.down = None
    assert shared_docs.sync_open(db) == 1
    assert plans.get(db, line.pid)["state"] == "approved" and started == ["build it"]


def _not_approved_when_a_reviewer_appeared(db, app, line, started):
    from brindle.pro import shared_docs
    from brindle.service import inbox

    before = messages(db)
    _refused_approval(app, line, "offline")
    line.down, line.view = None, {**NO_REVIEW, "reviewers": ONE}
    for _ in range(2):      # told once, and the next pass doesn't approve it either
        shared_docs.sync_open(db)
        gate = app.get(f"/v1/plans/{line.pid}").json()["gate"]
        assert plans.get(db, line.pid)["state"] == "open" and started == [] and messages(db) == before
        assert gate["approval_refused"] and gate["unconfirmed"] is None
    told = [i for i in inbox.items(db, None) if i.kind == "visual" and i.visual_id == line.pid]
    # Reading the plan doesn't clear it, so its card names no revision a read could settle.
    assert [(i.reason, i.visual_rev) for i in told] == [(gate["approval_refused"], None)]


def _stops_sharing_and_builds(db, app, line, started):
    from brindle.pro import shared_docs

    assert _refused_approval(app, line, "offline")["gate"]["unconfirmed"]["can_stop_sharing"]
    now = app.post(f"/v1/plans/{line.pid}/stop-sharing", json={"rev": 1}).json()
    assert now["gate"] is None and now["team_ended"] is False
    assert _approve(app, line).json()["state"] == "approved" and started == ["build it"]

    shared_docs.sync_open(db)                                   # the Library is still down: kept for later
    assert _unshares(db) == ["doc"] and line.calls == []
    line.down = None
    shared_docs.sync_open(db)
    assert line.calls == [("GET", "/analysis-docs/doc"), ("DELETE", "/analysis-docs/doc/share/group/t_1")]
    assert _unshares(db) == []


def _access_refusal_stands_until_the_library_answers(db, app, line, started):
    from brindle.pro import analysis_docs as ad
    from brindle.pro import shared_docs

    answers = [(403, {"error": "forbidden"})]
    line.patch.setattr(shared_docs, "sync", line.real_sync)
    line.patch.setattr(ad, "_call", lambda *a, **kw: answers[-1])
    refused = _refused_approval(app, line, "library_error")["gate"]["unconfirmed"]
    assert not refused["can_stop_sharing"] and not refused["approval_held"]
    assert app.post(f"/v1/plans/{line.pid}/stop-sharing", json={"rev": 1}).status_code == 409 and _unshares(db) == []

    answers.append((200, NO_REVIEW))
    assert shared_docs.sync_open(db) == 1 and started == []
    answers.append((503, {"error": "unavailable"}))             # an outage now: nothing has refused them
    assert _refused_approval(app, line, "library_error")["gate"]["unconfirmed"]["can_stop_sharing"]


def _reviewers_once_existed(db, line):
    from brindle.pro import analysis_docs as ad
    from brindle.pro import shared_docs

    # Only the read inside set_reviewers shows the reviewer: the answer that gets stored no longer lists them.
    line.patch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        200, {**NO_REVIEW, "reviewers": ONE} if method == "GET" else NO_REVIEW))
    shared_docs.set_reviewers(db, line.pid, [])


def _another_account(db, line):
    line.signed_in = "someone-else"


@pytest.mark.parametrize("scenario", [
    _approves_by_itself, _not_approved_when_a_reviewer_appeared, _stops_sharing_and_builds,
    pytest.param(_access_refusal_stands_until_the_library_answers, marks=pytest.mark.variant(
        "bypass attempt: a 403 from the Library is a refusal, not an outage, so it can't open the way around the review")),
])
def test_held_plan_when_the_library_is_down(db, session, outage, scenario):
    _, started = session
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        scenario(db, app, outage, started)


@pytest.mark.parametrize("arrange", [
    pytest.param(_reviewers_once_existed, marks=pytest.mark.variant(
        "bypass attempt: a required reviewer removed before the outage must not reopen the way out")),
    pytest.param(_another_account, marks=pytest.mark.variant(
        "bypass attempt: only the account that shared the plan may unshare it")),
])
def test_held_plan_when_the_library_is_down_refuses_stop_sharing(db, session, outage, arrange):
    _, started = session
    arrange(db, outage)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert not _refused_approval(app, outage, "offline")["gate"]["unconfirmed"]["can_stop_sharing"]
        refused = app.post(f"/v1/plans/{outage.pid}/stop-sharing", json={"rev": 1})
        assert refused.json()["error"]["code"] == "stop_sharing_refused" and refused.status_code == 409
        assert app.get(f"/v1/plans/{outage.pid}").json()["gate"] is not None and started == []
    assert _unshares(db) == []


def test_shared_doc_inbox_cards_follow_the_review_and_clear_when_acted_on(db, session, monkeypatch):
    from brindle import plan_docs
    from brindle.service import inbox

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    me = {"sub": "me"}
    monkeypatch.setattr(inbox, "_my_sub", lambda: me["sub"])
    kinds = lambda: [(i.kind, i.doc) for i in inbox._review_items(db, None)]  # noqa: E731

    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    assert plans.gate(db, plans._row(db, pid))["state"] == "ready"
    assert kinds() == []

    _shared(db, pid, {"rev": 1, "reviewers": ONE, "sign_offs": []})
    assert kinds() == []                                   # the author waits: no card yet
    from brindle.pro import review_queue

    asked = lambda on: review_queue._seen.__setitem__("a", [{"doc_id": "doc", "title": "t"}] if on else [])  # noqa: E731
    me["sub"] = "a"
    asked(True)
    assert kinds() == [("review_requested", "doc")]        # the Library asks the reviewer, and it opens the doc
    _shared(db, pid, {"rev": 1, "reviewers": ONE, "sign_offs": _signed_off("a")})
    asked(False)
    assert kinds() == []                                   # signing takes it off the queue
    me["sub"] = "me"
    assert kinds() == [("signed_off", "doc")]
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "s1"}, "No.", author=plan_docs.TEAMMATE + "a")
    assert kinds() == [("changes_requested", "doc")]
    _shared(db, pid, {"rev": 1, "reviewers": ONE, "sign_offs": []})
    me["sub"] = "a"
    assert kinds() == []                                   # asking for changes answers the request too
    with db.tx() as c:
        visual_offers._grant(c, "boss", "plan")          # the revision the person's redirect asks for
    mcp_server.propose_plan(PLAN + "\n\nRevised.", plan_id=pid)
    _shared(db, pid, {"rev": 2, "reviewers": ONE, "sign_offs": []}, local_rev=2, remote_rev=2)
    asked(True)
    assert kinds() == [("review_requested", "doc")]        # the answer was to r1: r2 needs its own review
    with monkeypatch.context() as m:
        m.setattr(inbox.identity_lock, "locked_by", lambda _id: True)
        assert [(i.doc, i.request_id) for i in inbox._review_items(db, None)] == [("doc", None)]   # the queue's card, no session link
    asked(False)
    me["sub"] = "me"
    assert kinds() == []                                   # the revised plan superseded the notification
    with monkeypatch.context() as m:
        m.setattr(inbox.identity_lock, "locked_by", lambda _id: True)
        assert kinds() == []                               # another identity's session shows nothing
    me["sub"] = None                                      # logged out: no cards, no error
    assert kinds() == []


@pytest.mark.variant("sending back a shared plan must remove the author's Inbox card until the next proposal")
def test_sent_back_plan_leaves_the_author_inbox_until_revised(db, session, monkeypatch):
    from brindle.pro import review_queue
    from brindle.service import inbox

    boss, _ = session
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: None)
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: ("me", None))
    monkeypatch.setitem(review_queue._seen, "me", [{"doc_id": "other-plan", "title": "Another plan"}])
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    plan_id = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    _shared(db, plan_id, {"rev": 1, "reviewers": ONE, "sign_offs": []})

    def cards():
        return {(item.kind, item.visual_id or item.doc) for item in inbox.items(db, None, snapshot_rows=[])
                if item.visual_id == plan_id or item.doc in ("doc", "other-plan")}

    reviewer_card = ("review_requested", "other-plan")
    waiting_card = ("waiting_approval", "doc")
    plan_card = ("visual", plan_id)
    assert cards() == {waiting_card, reviewer_card}

    sent_back = plans.decide(db, plan_id, 1, False, note="Explain the rollout.", approval=PERSON_IN_APP)
    assert sent_back["state"] == "redirected"
    assert cards() == {reviewer_card}

    revised = plans.propose(db, boss, PLAN + "\n\nRoll out to one org first.", plan_id=plan_id)
    assert revised["rev"] == 2
    assert cards() == {plan_card, reviewer_card}


@pytest.mark.variant("A truncated owner tag can hide only the publishing session and pause it on the next snapshot")
def test_plan_revision_sidebar_rejects_partial_owner(db, session, tmp_path, monkeypatch):
    from brindle import tmux

    boss, _ = session
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    plan_id = plans.open_plan(db, boss.id)["id"]
    plans.propose(db, boss, PLAN, plan_id=plan_id)
    plans.decide(db, plan_id, 1, False, note="Explain the rollout.", approval=PERSON_IN_APP)
    listing = "@1\t%1\t0\t\t\tboss\t\t1\n"
    monkeypatch.setattr(tmux, "_tmux", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=listing))
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        def sessions():
            return client.get("/v1/sessions", params={"repo": str(tmp_path)})

        assert [row["id"] for row in sessions().json()] == [boss.id]
        plans.propose(db, boss, PLAN + "\n\nOne org first.", plan_id=plan_id)
        db.update_agent(boss.id, status_since=time.time() - 120)
        complete = listing
        listing = listing[:listing.index("boss") + 2]
        # Failed reads preserve the existing sidebar. A successful empty list removes it.
        rows = sessions()
        snapshot = client.get("/v1/snapshot", params={"repo": str(tmp_path)})
        assert rows.status_code == 503, rows.json()
        assert snapshot.status_code == 503
        listing = complete
        assert [(r["id"], r["status"]) for r in sessions().json()] == [(boss.id, "idle")]


def test_plan_is_ready_when_the_person_asks_and_the_first_proposal_fills_it(db, session):
    from brindle.service import inbox

    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.holding(db, "boss")["id"]               # the plan exists before the supervisor writes a word
    draft = plans.get(db, pid)
    assert (draft["state"], draft["rev"], draft["sections"]) == ("writing", 0, [])
    [draft_notice] = [item for item in inbox.items(db, None, snapshot_rows=[]) if item.visual_id == pid]
    assert draft_notice.to_json().get("plan_writing") is True
    assert "behind plan" in asyncio.run(mcp_server.assign("developer", "anything", **work(db))) and started == []
    with pytest.raises(ServiceError) as e:
        plans.decide(db, pid, 0, True, approval=PERSON_IN_APP)     # nothing to approve yet
    assert e.value.code == "writing"

    assert mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2] == pid      # the same plan, now its first revision
    filled = plans.get(db, pid)
    assert (filled["state"], filled["rev"]) == ("open", 1) and filled["sections"]
    [proposal_notice] = [item for item in inbox.items(db, None, snapshot_rows=[]) if item.visual_id == pid]
    assert not proposal_notice.to_json().get("plan_writing")
    assert plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)["state"] == "approved"
    assert started == ["anything"]


def test_existing_plan_reference(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Build the plan.", typed=True)
    first = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    for text in ("Make the plan shorter.", "Make this plan simpler.", "Build the plan.",
                 "Build the approved plan.", "Make the first plan shorter.", "Make the billing plan shorter.",
                 "Write the billing plan in plain English.",
                 "Build our billing plan.", "Can you do the other plan now?", "I want you to build the whole plan.",
                 "Open the plan view.", "Show me the planning doc.", "Make the new plan shorter.",
                 "Write the plan for billing.", "Enter plan mode.", "Plan this out.",
                 "Build a plan we already approved.", "Show me a planning doc you already wrote.",
                 "Build a plan for billing that we already approved."):
        visual_offers.person_spoke(db, boss, text, typed=True)
        assert [p["id"] for p in plans.open_plans(db, boss.id)] == [first], text
        assert not visual_offers._plan_wanted(db.conn, boss.id), text

    plans.cancel(db, first, 1, person=True)
    visual_offers.person_spoke(db, boss, "Make a plan.", typed=True)
    [draft] = plans.open_plans(db, boss.id)
    assert mcp_server.propose_plan(PLAN, plan_id=draft["id"]).split()[2] == draft["id"]
    plans.decide(db, draft["id"], 1, True, approval=PERSON_IN_APP, then_build=True)
    # With only approved plans, a change to one still opens nothing.
    for text in ("Make the billing plan shorter.", "Build the plan.", "Write the plan."):
        visual_offers.person_spoke(db, boss, text, typed=True)
        assert not plans.open_plans(db, boss.id), text
        assert not visual_offers._plan_wanted(db.conn, boss.id), text

    for count, text in enumerate(("Write another plan.", "Create another planning doc.",
                                  "Write a migration plan.", "Make another plan.", "Make a new planning doc.",
                                  "I need a new plan."), start=1):
        visual_offers.person_spoke(db, boss, text, typed=True)
        assert len(plans.open_plans(db, boss.id)) == count, text
        mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db))
        assert not visual_offers._plan_wanted(db.conn, boss.id)


@pytest.mark.parametrize("answer,made", [
    pytest.param("1", True, marks=pytest.mark.variant("a new plan named like the one there is")),
    pytest.param("0", False, marks=pytest.mark.variant("judged a change to the plan there is")),
])
def test_words_about_the_plan_are_left_to_the_classifier(db, session, monkeypatch, answer, made):
    from brindle import intent

    prompts = []
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", lambda prompt, budget: prompts.append(prompt) or answer)
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.", typed=True)
    first = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    visual_offers.person_spoke(db, boss, "Make the plan for search.", typed=True)
    assert [p["id"] for p in plans.open_plans(db, boss.id)] == [first]     # no draft by itself
    try:
        mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.")
    except ToolError:
        pass
    assert len(plans.open_plans(db, boss.id)) == (2 if made else 1)
    assert len(prompts) == 1


@pytest.mark.parametrize("then", [
    pytest.param("restart", marks=pytest.mark.variant("the process exits between the Yes and its draft")),
    pytest.param("opens", marks=pytest.mark.variant("the draft opens: it uses the Yes")),
    pytest.param("proposed first", marks=pytest.mark.variant("a proposal uses the Yes before the draft opens")),
])
def test_yes_to_the_offer_allows_one_plan_from_the_moment_it_commits(db, session, monkeypatch, then):
    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Billing")
    assert db.open_plan_offer(boss.id, "Billing", plans.OFFER_OPEN + "billing")
    begin = plans.begin

    def between(*args, **kwargs):
        if then == "restart":
            raise SystemExit    # the process is gone between the answer's commit and the draft's
        if then == "proposed first":
            monkeypatch.setattr(plans, "begin", begin)
            with pytest.raises(ToolError):      # it opens the Yes's draft, to be named
                mcp_server.propose_plan(PLAN)
        return begin(*args, **kwargs)

    monkeypatch.setattr(plans, "begin", between)
    with pytest.raises(SystemExit) if then == "restart" else nullcontext():
        plans.answer_offer(db, boss.id, "billing", True)
    if then == "restart":
        monkeypatch.setattr(plans, "begin", begin)
        with pytest.raises(ToolError):
            mcp_server.propose_plan(PLAN)
    mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db))
    [plan] = plans.open_plans(db, boss.id)
    assert (plan["state"], plan["rev"]) == ("open", 1)
    with pytest.raises(ToolError):
        mcp_server.propose_plan("# Unasked\n\n## Goal\n\nNobody asked.", plan_id="new")


@pytest.mark.variant("several open plans: each is revised and cancelled on its own")
def test_session_creates_multiple_plans(db, session):
    """Each fresh ask makes a plan of its own beside the open ones: revised by its id, holding its own work."""
    boss, started = session
    split = [{"id": "schema", "title": "Schema", "test": "true"}]
    state = lambda pid: (lambda p: (p["state"], p["rev"]))(plans.get(db, pid))  # noqa: E731
    ids = lambda: [r["id"] for r in db.conn.execute(  # noqa: E731
        "SELECT id FROM plans WHERE root_id='boss' AND state IN ('writing','open') ORDER BY rowid")]

    asked = time.time()
    visual_offers.person_spoke(db, boss, "Make a planning doc.", said_at=asked)
    first = mcp_server.propose_plan(PLAN, split=split, plan_id=waiting_draft(db)).split()[2]
    with pytest.raises(ToolError, match=first):
        mcp_server.propose_plan("# Unasked\n\n## Goal\n\nNobody asked.")
    # Two more asks reach brindle together, both sent before either has its plan.
    sent = asked + 1
    visual_offers.person_spoke(db, boss, "Make another planning doc.", said_at=sent)
    visual_offers.person_spoke(db, boss, "Cancel the plan for org presets.")
    assert len(ids()) == 2  # The only empty draft belongs to search.
    visual_offers.person_spoke(db, boss, "Write another plan.", said_at=sent + 1)
    second, third = ids()[1:]
    visual_offers.person_spoke(db, boss, "Cancel the plan for search.")
    assert ids() == [first, second, third]  # no way to identify a named draft among several being written
    assert mcp_server.propose_plan("# Billing\n\n## Goal\n\nInvoices.", split=split, plan_id=third).split()[2] == third
    assert [state(pid) for pid in (first, second, third)] == [("open", 1), ("writing", 0), ("open", 1)]
    # Revising one spends nothing another plan needs, and changes no other.
    mcp_server.propose_plan(PLAN + "\n\nRevised.", split=split, plan_id=first)
    assert mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", split=split, plan_id=waiting_draft(db)).split()[2] == second
    assert [state(pid) for pid in (first, second, third)] == [("open", 2), ("open", 1), ("open", 1)]

    # The same messages reported again open nothing and leave no request to spend.
    for text, at in (("Make a planning doc.", asked), ("Make a planning doc.", sent), ("Write another plan.", sent + 1)):
        visual_offers.person_spoke(db, boss, text, said_at=at)
    assert ids() == [first, second, third]
    with pytest.raises(ToolError, match=first):
        mcp_server.propose_plan("# Unasked\n\n## Goal\n\nNobody asked.")

    for pid, task in ((first, "presets"), (third, "invoices")):
        goal = work(db) if pid == third else {}
        assert f"behind plan {pid}" in asyncio.run(
            mcp_server.assign("developer", task, plan_worker=f"{pid}:schema", **goal))
    # Work for the session's goal waits while any plan is open.
    assert "behind plans" in asyncio.run(mcp_server.assign("developer", "the goal's own", **work(db)))
    assert [plans.holding_count(db, "boss", pid) for pid in (first, second, third)] == [2, 1, 2]
    # Building one plan starts its work alone; cancelling another holds only that plan's for the supervisor.
    plans.decide(db, third, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert started == ["invoices"] and ids() == [first, second]
    plans.cancel(db, first, 2, person=True)
    held = {t.task_text for t in db.list_tasks() if db.cancelled_hold(t.id)}
    assert held == {"presets"} and started == ["invoices"]
    assert plans.holding_count(db, "boss", second) == 1     # the goal's own, not what the cancelled plan left
    plans.decide(db, second, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert started == ["invoices", "the goal's own"]


@pytest.mark.parametrize("offer", [
    pytest.param(False, marks=pytest.mark.variant(
        "a multiline chat ask already opened its plan in send_message before OpenCode echoed it")),
    pytest.param(True, marks=pytest.mark.variant(
        "the generated Yes answer also contains a planning request")),
])
def test_plan_delivery_echo(db, session, offer):
    boss, _ = session
    db.update_agent(boss.id, provider="opencode")
    db.add_autopilot(boss.id)
    if offer:
        db.update_autopilot(boss.id, goal="Billing")
        assert db.open_plan_offer(boss.id, "Billing", plans.OFFER_OPEN + "billing")
        plans.answer_offer(db, boss.id, "billing", True)
    else:
        agents.send_message(db, boss.id, "Hello there.\nMake a planning doc for billing.", person=True)
    mail, = db.conn.execute("SELECT id, body FROM inbox WHERE agent_id=? AND sender_id=?", (boss.id, PERSON_SENDER))
    db.mark_delivered(mail["id"])
    db.update_autopilot(boss.id, state="blocked")
    original, = plans.open_plans(db, boss.id)
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": agents.text_delivery(mail["body"], PERSON_SENDER)})
    assert plans.open_plans(db, boss.id) == [original]
    assert db.get_autopilot(boss.id).state == "running"


@pytest.mark.variant("an ask plain enough to open its draft at once, appended to a stopped delivery")
def test_stopped_delivery_keeps_the_appended_plan_ask(db, session):
    boss, _ = session
    agents.send_message(db, boss.id, "Make a planning doc for billing.", person=True)
    mail, = db.conn.execute("SELECT id, body FROM inbox WHERE sender_id=?", (PERSON_SENDER,))
    db.record_pane_delivery(mail["id"], boss.id, json.dumps({
        "message_id": mail["id"], "stage": "body", "stopped": True, "body": mail["body"], "lead": agents.PERSON_LEAD}))
    prompt = agents.text_delivery(mail["body"], PERSON_SENDER) + "\nWrite another plan."
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": prompt})
    assert len(plans.open_plans(db, boss.id)) == 2


@pytest.mark.parametrize("reply", [
    pytest.param("Make the plan for search.", marks=pytest.mark.variant("an appended ask about a plan it has")),
    pytest.param("ok so lets test the plan, please make a test one",
                 marks=pytest.mark.variant("an appended ask the first pass doesn't recognize at all")),
])
def test_stopped_delivery_keeps_words_for_the_classifier(db, session, monkeypatch, reply):
    from brindle import intent

    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "prefetch_from_hook", lambda *args: None)
    monkeypatch.setattr(intent, "_ask", lambda prompt, budget: "1")
    boss, _ = session
    agents.send_message(db, boss.id, "Make a planning doc for billing.", person=True)
    mail, = db.conn.execute("SELECT id, body FROM inbox WHERE sender_id=?", (PERSON_SENDER,))
    db.record_pane_delivery(mail["id"], boss.id, json.dumps({
        "message_id": mail["id"], "stage": "body", "stopped": True, "body": mail["body"], "lead": agents.PERSON_LEAD}))
    prompt = agents.text_delivery(mail["body"], PERSON_SENDER) + "\n" + reply
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": prompt})
    mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert len(plans.open_plans(db, boss.id)) == 2


@pytest.mark.variant("cancelled between the Yes and its draft: the accepted offer held work for good")
def test_a_cancel_before_the_yes_draft_opens_releases_the_hold(db, session, monkeypatch):
    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Billing")
    assert db.open_plan_offer(boss.id, "Billing", plans.OFFER_OPEN + "billing")
    begin = plans.begin

    def after_a_cancel(*args, **kwargs):
        visual_offers.person_spoke(db, boss, "Never mind, cancel the plan.", typed=True)
        return begin(*args, **kwargs)

    monkeypatch.setattr(plans, "begin", after_a_cancel)
    plans.answer_offer(db, boss.id, "billing", True)
    assert plans.open_plans(db, boss.id) == [] and plans.holding(db, boss.id) is None


@pytest.mark.parametrize("opened", [
    pytest.param(False, marks=pytest.mark.variant("a cancel sent before the Yes, read back late, dismissed the Yes")),
    pytest.param(True, marks=pytest.mark.variant("cancelling an older draft dismissed a newer Yes")),
])
def test_an_older_cancel_leaves_a_newer_yes(db, session, monkeypatch, opened):
    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Billing")
    none = lambda *args, **kwargs: None    # the draft isn't open yet  # noqa: E731
    if not opened:
        monkeypatch.setattr(plans, "begin", none)
    visual_offers.person_spoke(db, boss, "Make a planning doc.", typed=True)
    monkeypatch.setattr(plans, "begin", none)
    sent = visual_offers.wall_clock()
    assert db.open_plan_offer(boss.id, "Billing", plans.OFFER_OPEN + "billing")
    plans.answer_offer(db, boss.id, "billing", True)
    visual_offers.person_spoke(db, boss, "Never mind, cancel the plan.", typed=True, said_at=sent)
    assert db.get_autopilot(boss.id).plan_offer == plans.OFFER_ACCEPTED


@pytest.mark.variant("upgrade: a Yes whose draft never opened could not be called off any more")
def test_a_cancel_releases_a_yes_stored_by_an_older_brindle(db, session):
    from brindle import db as db_module

    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Billing")
    assert db.open_plan_offer(boss.id, "Billing", plans.OFFER_ACCEPTED)
    db.conn.execute("INSERT INTO visual_scoped_grants VALUES (?,1,0,'plan')", (boss.id,))
    db_module._set_up.pop(db.path)      # as the upgraded brindle's first open
    DB(db.path).conn.close()
    visual_offers.person_spoke(db, boss, "Never mind, cancel the plan.", typed=True)
    assert db.get_autopilot(boss.id).plan_offer == plans.OFFER_DISMISSED


@pytest.mark.variant("the prompt a session starts with is reported again by its CLI's hook: one ask made two plans")
def test_the_launch_prompts_second_report_opens_no_second_plan(db, repo, monkeypatch):
    from brindle import workspaces
    from brindle.service import sessions

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)
    boss = sessions.launch(db, workspaces.adopt_root(db, str(repo)), provider="claude",
                           prompt="Make a planning doc.").agent
    plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))
    count = lambda: db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]  # noqa: E731

    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "Make a planning doc."})
    assert count() == 1
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "Make a planning doc."})     # typed again: a new ask
    assert count() == 2


@pytest.mark.variant("an ask reported late dated its draft before an older close: Continue reopened both")
def test_continue_reopens_only_what_the_last_close_closed(db, session):
    boss, _ = session
    sent = time.time()
    visual_offers.person_spoke(db, boss, "Make a planning doc.", said_at=sent - 1)
    [old] = plans.open_plans(db, boss.id)
    plans.close_with_session(db, "boss")        # left behind: the session goes on
    visual_offers.person_spoke(db, boss, "Make another plan.", said_at=sent)
    [new] = plans.open_plans(db, boss.id)
    plans.close_with_session(db, "boss")

    plans.reopen_with_session(db, "boss")

    assert [p["id"] for p in plans.open_plans(db, boss.id)] == [new["id"]] != [old["id"]]


@pytest.mark.variant("continuing a session reopened only its newest plan and lost the others")
def test_a_continued_session_gets_all_its_open_plans_back(db, session):
    boss, _ = session
    made = []
    for text in ("Make a planning doc.", "Write another plan.", "Write another plan."):
        visual_offers.person_spoke(db, boss, text)
        made.append(mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2])
    plans.decide(db, made[2], 1, True, approval=PERSON_IN_APP, then_build=True)
    states = lambda: [plans.get(db, pid)["state"] for pid in made]  # noqa: E731

    plans.close_with_session(db, "boss")
    assert states() == ["closed", "closed", "approved"]
    receipt = plans.reopen_with_session(db, "boss")
    assert states() == ["open", "open", "approved"]
    plans.restore_closed_after_failed_resume(db, receipt)
    assert states() == ["closed", "closed", "approved"]


def test_only_the_person_decides_and_only_when_they_asked(db, session, monkeypatch):
    from brindle import approval_sources

    boss, started = session
    with pytest.raises(ToolError, match="ask for one"):
        mcp_server.propose_plan(PLAN)                    # nobody asked for a plan
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]

    before = messages(db)
    assert mcp_server.approve_plan(pid).startswith("Not decided")
    with pytest.raises(ServiceError) as e:
        plans.decide(db, pid, 1, True, approval=None)
    assert e.value.code == "forbidden"
    assert plans.get(db, pid)["state"] == "open" and messages(db) == before
    assert "behind plan" in asyncio.run(mcp_server.assign("developer", "anything", **work(db))) and started == []

    class ApprovalService:
        name = "approval-service"

        def vouches(self, release):
            return release.approval is not None and release.approval.source == self.name

    source = ApprovalService()
    monkeypatch.setattr(approval_sources, "SOURCES", (*approval_sources.SOURCES, source))
    plans.decide(db, pid, 1, True, approval=approval_sources.Approval(source.name), then_build=True)
    assert started == ["anything"]
    rows = db.conn.execute("SELECT i.id, i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id "
                           "WHERE p.plan_id=? ORDER BY i.id", (pid,)).fetchall()
    assert len(rows) == 3 and all(row["sender_id"] is None for row in rows)
    events = bus.tail(db, kinds=("message.queued",), root_id=boss.id)
    senders = {e["payload"]["message_id"]: e["payload"]["sender_id"] for e in events}
    assert all(senders[row["id"]] is None for row in rows)

