"""Build a shared plan from the board on a machine it was not written on
(docs/design/plan-ownership-spec.md, w6): the server's claim, the import as an approved plan,
and a linked assign that starts at once."""

import asyncio
import json
import time
from pathlib import Path

import pytest

from brindle import agents, mcp_server, plan_docs, plans
from brindle import plan_ownership as po
from brindle.db import Agent
from brindle.pro import analysis_docs as ad
from brindle.service.errors import ServiceError
from test_plan_taken import ownership
from test_plans import DECISIONS, PLAN, session  # noqa: F401 - session is a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
DOC = "doc_plan1"
KEY = "a" * 64          # the plan's repository key, as the server holds it
# The approved revision as the Library's design detail gives it (the parts an import reads).
# ``confirmed`` is the viewer's own vote (the builder, Priya); the author's pick is in ``votes``.
VIEW = {"rev": 3, "title": "Org presets", "markdown": PLAN, "ask": "Presets per org.",
        "decisions": [{**DECISIONS[0], "votes": {"org": ["u_priya"], "repo": ["u_maya"]}, "confirmed": "org"}],
        "split": [{"id": "schema", "title": "Schema"}], "created_by": "u_maya"}


def test_build_imports_the_approved_plan_and_a_linked_assign_starts(db, session):
    boss, started = session
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    assert plans.get(db, pid)["root_id"] == boss.id
    assert plans.get(db, pid)["state"] == "approved"
    origin = json.loads(db.conn.execute("SELECT origin FROM plans WHERE id=?", (pid,)).fetchone()["origin"])
    assert (origin["doc_id"], origin["rev"], origin["author"]) == (DOC, 3, "u_maya")
    # The author's approval picks reach the build (F1), not the builder's own vote.
    assert plan_docs.confirmed(db, plans.get(db, pid)) == {"d1": "repo"}
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert started == ["schema"]


class Crash(BaseException):
    """brindle stopping between two steps of a Build (not an error it handles)."""


@pytest.fixture
def board(db, session, monkeypatch):
    """The Library's side of a Build, replayed from the contract fixtures: the design (with the
    plan's repository key) and the build route, which claims once and answers a repeat by the
    builder at the same revision with the claim it holds (spec 5.2). Sessions are recorded."""
    boss, started = session
    line = type("Board", (), {})()
    line.calls, line.sessions = [], []
    reply = json.loads((FIXTURES / "build.reply.json").read_text())
    line.claim = reply["body"]["ownership"]["build"]["at"]

    def call(method, path, body=None, **kw):
        line.calls.append((method, path))
        if (method, path) == ("GET", f"/analysis-docs/{DOC}/design"):
            return 200, {**VIEW, "repo_key": KEY}
        assert (method, path, body) == ("POST", f"/analysis-docs/{DOC}/design/ownership/build", {"rev": 3})
        return reply["status"], reply["body"]

    def start_session(db_, repo_root):
        root = Agent(f"sup{len(line.sessions) + 1}", boss.workspace_id, "supervisor", "claude", None, "interactive",
                     "idle", "%2", None, time.time(), headless=1)
        db_.add_agent(root)
        line.sessions.append(root.id)
        return root.id

    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "_org_id", lambda client=None, store=None: "org_1")
    monkeypatch.setattr(po, "repo_key_of", lambda root, org, **kw: KEY if root == db.get_workspace(
        boss.workspace_id).repo_root else None)
    monkeypatch.setattr(po, "_start_session", start_session)
    monkeypatch.setattr(agents, "flush", lambda db_, agent_id: False)
    line.started = started
    return line


def briefs(db, root: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=?", (root,)).fetchone()[0]


@pytest.mark.parametrize("stops_in", ["_start_session", "import_plan", pytest.param("_brief", marks=pytest.mark.variant(
    "imported but never briefed: a resume that skips the brief once the plan exists leaves the session idle"))])
def test_a_build_stopped_between_steps_resumes_without_a_second_claim_or_session(db, board, monkeypatch, stops_in):
    real = getattr(po, stops_in)

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, stops_in, real)
        raise Crash
    monkeypatch.setattr(po, stops_in, crash_once)
    with pytest.raises(Crash):
        po.build_from_board(db, DOC, 3)
    got = po.build_from_board(db, DOC, 3)
    pid, root = got["plan_id"], got["session"]
    # One local plan, in the one session the Build started, built under the claim the server holds.
    assert [tuple(r) for r in db.conn.execute("SELECT id, root_id FROM plans WHERE library_doc_id=?",
                                              (DOC,))] == [(pid, root)]
    assert board.sessions == [root] and got["ownership"]["build"]["state"] == "claimed"
    origin = json.loads(db.conn.execute("SELECT origin FROM plans WHERE id=?", (pid,)).fetchone()[0])
    assert origin["built_at"] == board.claim
    assert briefs(db, root) == 1
    po.build_from_board(db, DOC, 3)       # pressed again once built: nothing is done twice
    assert (len(board.sessions), briefs(db, root)) == (1, 1)
    # The builder's supervisor assigns the split as linked tasks, which start at once.
    monkeypatch.setenv("BRINDLE_AGENT_ID", root)
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert board.started == ["schema"]


def test_build_without_a_checkout_of_the_plans_repository_claims_nothing(db, board, monkeypatch):
    monkeypatch.setattr(po, "repo_key_of", lambda root, org, **kw: "b" * 64)
    with pytest.raises(ServiceError) as e:
        po.build_from_board(db, DOC, 3)
    assert (e.value.http_status, e.value.code) == (409, po.NOT_CLONED)
    assert board.calls == [("GET", f"/analysis-docs/{DOC}/design")] and board.sessions == []
