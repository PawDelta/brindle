"""Linking a session to a plan, shipping one by hand, and the Inbox's "Ready to ship?"."""

import asyncio
import time

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from brindle import cli, mcp_server, plan_docs, plans, visual_offers
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import holds, peer, routes_read
from brindle.daemon.app import build_app
from brindle.daemon.auth import Guard
from brindle.db import Agent
from brindle.service import inbox
from brindle.service.errors import ServiceError
from test_plan_take import DOC, VIEW, Crash, board  # noqa: F401 - board is a fixture
from test_plan_taken import approved_shared_plan, library, ownership  # noqa: F401 - library is a fixture
from test_plans import AUTH, PLAN, TOKEN, session  # noqa: F401 - session is a fixture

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
    pid = plans.propose(db, root, PLAN, split=CARDS)["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    if build:
        plans.build(db, pid, 1, approval=PERSON_IN_APP)
    return pid


def assign(monkeypatch, session_id: str, plan_id: str, card: str) -> None:
    monkeypatch.setenv("BRINDLE_AGENT_ID", session_id)
    asyncio.run(mcp_server.assign("developer", card, plan_worker=f"{plan_id}:{card}"))


def task_of(db, plan_id: str, card: str) -> str | None:
    row = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=? AND worker_id=?", (plan_id, card)).fetchone()
    return row["task_id"] if row else None


def refused(code: str, call) -> None:
    with pytest.raises(ServiceError) as e:
        call()
    assert e.value.code == code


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
    pytest.param("planning", po.SESSION_HAS_PLAN, id="target-holds-another-plan"),
])
def test_a_never_shared_link_is_refused_and_leaves_the_plan(db, session, monkeypatch, meanwhile, code):
    boss, _ = session
    other, third = supervisor(db, boss, "other"), supervisor(db, boss, "third")
    pid = written_plan(db, boss)
    holder = "boss"
    if meanwhile == "planning":
        written_plan(db, other)
    else:
        real = po._attach

        def second_link_first(db_, plan_id, root_id, **kw):
            monkeypatch.setattr(po, "_attach", real)
            real(db_, plan_id, third.id)                # the other link lands between our read and our write
            real(db_, plan_id, root_id, **kw)

        monkeypatch.setattr(po, "_attach", second_link_first)
        holder = "third"
    refused(code, lambda: po.link_session(db, pid, "other"))
    assert plans.get(db, pid)["root_id"] == holder


def test_a_never_shared_plan_ships_moves_back_and_a_link_clears_the_mark(db, session, monkeypatch):
    boss, started = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)

    def listed_phase():
        return [r["draft"]["phase"] for r in routes_read._local_plan_drafts(db, None, set(), set())
                if r["doc_id"] == pid]

    def shipped_at():
        return db.conn.execute("SELECT shipped_at FROM plan_versions WHERE plan_id=?", (pid,)).fetchone()[0]

    assign(monkeypatch, "boss", pid, "ui")              # queued behind the unbuilt plan
    queued = task_of(db, pid, "ui")
    assert po.ship(db, pid, "shipped")["phase"] == "shipped"
    assert shipped_at() is not None
    # Shipping doesn't start what waited for Build: it is held, and its supervisor told.
    assert not started
    assert any(queued in r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id='boss'"))
    assert listed_phase() == ["shipped"]               # its session is still there: it must not drop off the list
    assert po.ship(db, pid, "approved")["phase"] == "approved"
    assert shipped_at() is None
    assert plans.get(db, pid)["state"] == "open"        # nothing started: waiting for Build again

    po.ship(db, pid, "shipped")
    po.link_session(db, pid, "other")
    assert plans.phase(db, pid) == "building" and not po.is_shipped(db, pid)

    assign(monkeypatch, "other", pid, "schema")
    assert started == ["schema"]
    assert po.ship(db, pid, "shipped")["phase"] == "shipped"       # allowed while its build runs
    assert po.ship(db, pid, "approved")["phase"] == "building"     # its work started

    po.ship(db, pid, "shipped")
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    assign(monkeypatch, "other", pid, "ui")                 # waits behind the draft
    assert started == ["schema"]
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


@pytest.mark.variant("an older record marks a shipped plan on its build claim alone, with no `moved`")
def test_a_plan_the_library_records_as_shipped_leaves_its_session_free(db, session, board):
    boss, _ = session
    supervisor(db, boss, "other")
    block = ownership("build")
    po.import_plan(db, DOC, VIEW, {**block, "build": {**block["build"], "state": "shipped"}}, root_id=boss.id)
    pid = written_plan(db, db.get_agent("other"))
    assert po.link_session(db, pid, boss.id)["session"] == boss.id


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
def test_a_private_library_copy_leaves_a_plan_unshared(db, session):
    """The background save gives an approved plan a private document: shipping and linking it, by
    either id, stay on this machine."""
    boss, _ = session
    supervisor(db, boss, "other")
    pid = written_plan(db, boss)
    db.conn.execute("UPDATE plans SET library_doc_id='doc_private' WHERE id=?", (pid,))

    assert po.ship(db, pid, "shipped")["phase"] == "shipped"
    assert po.ship(db, "doc_private", "approved")["phase"] == "approved"
    assert po.link_session(db, pid, "other")["session"] == "other"
    assert po.link_session(db, "doc_private", boss.id)["plan_id"] == pid
    assert plans.get(db, pid)["root_id"] == boss.id


@pytest.mark.parametrize("state", [
    pytest.param(None, id="another-sessions-copy", marks=pytest.mark.variant(
        "another session on this machine holds the copy: it moves, and is not imported a second time")),
    pytest.param("taken", id="taken-copy", marks=pytest.mark.variant(
        "the previous owner's machine links again: its taken copy comes back, not a second import")),
])
def test_linking_a_shared_plan_brings_the_copy_already_here(db, session, board, state):
    boss, _ = session
    supervisor(db, boss, "other")
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    if state:
        db.conn.execute("UPDATE plans SET state=? WHERE id=?", (state, pid))
    got = po.link_session(db, DOC, "other")
    assert (got["plan_id"], got["session"]) == (pid, "other")
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1
    assert (plans.get(db, pid)["root_id"], plans.get(db, pid)["state"]) == ("other", "approved")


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
    got = po.link_session(db, DOC, boss.id)
    assert plans.get(db, got["plan_id"])["root_id"] == boss.id
    assert [c for c in board.calls if c[0] == "POST"] == [("POST", f"/analysis-docs/{DOC}/design/ownership/build")] * 2


@pytest.mark.parametrize("headers, reached", [
    pytest.param({}, True, id="an-agent-on-the-socket"),
    pytest.param({"origin": "https://evil.example"}, False, id="a-browser",
                 marks=pytest.mark.variant("the no-token door for plan commands must still refuse a browser")),
])
def test_only_the_plan_cli_routes_admit_a_caller_with_no_token(monkeypatch, headers, reached):
    monkeypatch.setattr(peer, "TCP_ONLY", False)
    seen: list[str] = []

    async def route(scope, receive, send):
        seen.append(scope["path"])

    async def nothing(*_):
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/v1/plans/v_1/link", "query_string": b"",
             "headers": [(k.encode(), v.encode()) for k, v in headers.items()], peer.PEER_PID: 4242}
    asyncio.run(Guard(route, TOKEN)(scope, nothing, nothing))
    assert bool(seen) is reached


def test_ready_to_ship_lists_what_is_left_and_not_yet_lasts_until_a_merge(db, session, monkeypatch):
    pid = written_plan(db, session[0], build=True)
    for card in ("schema", "ui"):
        assign(monkeypatch, "boss", pid, card)

    def ready():
        return [i for i in inbox.items(db, None, panes={}) if i.kind == "plan_ship_ready"]

    def merge(card):
        db.update_task(task_of(db, pid, card), state="merged")

    assert ready() == []
    db.add_autopilot("boss", enabled=False)
    db.update_autopilot("boss", state="done")          # the goal is reached with nothing merged
    (item,) = ready()
    assert (item.plan_id, item.merged, item.total, item.not_done) == (pid, 0, 2, ["Schema", "UI"])

    inbox.dismiss_item(db, item.to_json())             # Not yet
    assert ready() == []
    merge("schema")
    assert [(i.merged, i.not_done) for i in ready()] == [(1, ["UI"])]

    db.update_autopilot("boss", state="running")       # no reached goal: every card merged is enough
    assert ready() == []
    merge("ui")
    assert [(i.merged, i.not_done) for i in ready()] == [(2, [])]
    po.ship(db, pid, "shipped")
    assert ready() == []
