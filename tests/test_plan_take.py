"""Build a shared plan from the board on a machine it was not written on
(docs/design/plan-ownership/spec.md, w6): the server's claim, the import as an approved plan,
and a linked assign that starts at once."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import agents, mcp_server, plan_docs, plan_progress, plans, visual_offers
from brindle import plan_ownership as po
from brindle.db import Agent
from brindle.pro import analysis_docs as ad
from brindle.pro import license, shared_docs, shared_reader
from brindle.service.errors import ServiceError
from test_plan_taken import ownership
from test_plans import DECISIONS, PLAN, session  # noqa: F401 - session is a fixture
from plan_drafts import waiting_draft

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
DOC = "doc_plan1"
KEY = "a" * 64          # the plan's repository key, as the server holds it
# The approved revision as the Library's design detail gives it (the parts an import reads).
# ``confirmed`` is the viewer's own vote (the builder, Priya); the author's pick is in ``votes``.
VIEW = {"rev": 3, "title": "Org presets", "markdown": PLAN, "ask": "Presets per org.",
        "decisions": [{**DECISIONS[0], "votes": {"org": ["u_priya"], "repo": ["u_maya"]}, "confirmed": "org"}],
        "split": [{"id": "schema", "title": "Schema"}], "created_by": "u_maya"}


# A view with no title of its own (the Library names none for a plan saved without one) is named by
# the text's heading.
@pytest.mark.parametrize("view", [
    pytest.param(VIEW, id="titled", marks=pytest.mark.variant(
        "the import's own checks: the copy's origin (doc, rev, author), the author's picks (F1), its title and that "
        "the app can open it; the inherited-done test imports a titled plan too but checks none of these")),
    pytest.param({k: v for k, v in VIEW.items() if k != "title"}, id="untitled", marks=pytest.mark.variant(
        "the Library's design view has no title: the plan is named by its heading instead of failing or 'Plan'")),
])
def test_build_imports_the_approved_plan_and_a_linked_assign_starts(db, session, view):
    boss, started = session
    pid = po.import_plan(db, DOC, view, ownership("build"), root_id=boss.id)
    assert po._title_of(db, plans.get(db, pid)) == "Org presets"
    assert plans.get(db, pid)["root_id"] == boss.id
    assert plans.get(db, pid)["state"] == "approved"
    origin = json.loads(db.conn.execute("SELECT origin FROM plans WHERE id=?", (pid,)).fetchone()["origin"])
    assert (origin["doc_id"], origin["rev"], origin["author"]) == (DOC, 3, "u_maya")
    # The author's approval picks reach the build (F1), not the builder's own vote.
    assert plans.to_dto(db, plans.get(db, pid))["verdict"]["picks"] == {"d1": "repo"}     # the app can open it
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert started == ["schema"]


def test_an_imported_plan_sync_sends_no_votes(db, session, monkeypatch):
    boss, _ = session
    # The builder (Priya) never voted on the Library: the head's ``confirmed``, which is per caller, is null.
    head = {**VIEW, "decisions": [{**VIEW["decisions"][0], "confirmed": None}], "ownership": ownership("build")}
    pid = po.import_plan(db, DOC, head, ownership("build"), root_id=boss.id)
    sent = []

    def call(method, path, body=None, **kw):
        sent.append((method, path))
        return 200, (head if method == "GET" else {})
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(
        sub="u_priya", org_id="org_1", in_grace=False, features=frozenset((ad.FEATURE, shared_docs.TEAM_FEATURE))))
    monkeypatch.setattr(shared_docs, "save_owed", lambda *a, **kw: None)
    monkeypatch.setattr(shared_docs, "_send_unshares", lambda *a, **kw: None)
    monkeypatch.setattr(shared_reader, "drain_pending", lambda *a, **kw: None)
    assert shared_docs.sync_open(db) == 1
    # The author's picks the import keeps are not the builder's votes: none is posted under the builder's account.
    assert [p for m, p in sent if m == "POST" and p.endswith("/votes")] == []
    # A vote the builder casts on it is theirs, and is sent.
    db.conn.execute("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at)"
                    " VALUES (?, 'd1', ?, 'org', 1, 1.0)", (pid, plan_docs.PERSON))
    shared_docs.sync_open(db)
    assert [p for m, p in sent if m == "POST" and p.endswith("/votes")] == [f"/analysis-docs/{DOC}/design/votes"]


def test_work_the_previous_builder_merged_shows_merged_and_ships_with_the_rest(db, session, monkeypatch):
    boss, _ = session
    view = {**VIEW, "split": [{"id": "schema", "title": "Schema"}, {"id": "ui", "title": "UI"}]}
    # The previous builder released it with worker schema merged and on the remote.
    block = {**ownership("build"), "last_release": {"by": {"id": "u_jon", "name": "Jon"}, "at": 1796000200,
                                                    "note": None, "done": ["schema"], "branches": [],
                                                    "reason": None}}
    pid = po.import_plan(db, DOC, view, block, root_id=boss.id)
    assert [t["state"] for t in plans.doc_tasks(db, DOC)] == ["merged", "queued"]
    sent = []

    def call(method, path, body=None, **kw):
        sent.append((path.rsplit("/", 1)[1], body))
        return 200, {"ownership": ownership("release") if path.endswith("/release") else block}
    monkeypatch.setattr(ad, "_call", call)
    asyncio.run(mcp_server.assign("developer", "ui", plan_worker=f"{pid}:ui"))
    (link,) = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=?", (pid,)).fetchall()
    db.update_task(link["task_id"], state="merged")
    # Every worker of the split merged: the progress the Library reads Shipped from.
    assert plan_progress.publish_progress(db, pid) is True
    assert sent[-1][1]["workers"] == [{"id": "schema", "state": "merged"}, {"id": "ui", "state": "merged"}]
    # Released again by this builder (ui's merge only here): schema is still recorded done.
    monkeypatch.setattr(po, "_signed_in_first", lambda *_: "u_priya")
    po.release_build(db, pid, push=False)
    assert sent[-1][0] == "release" and sent[-1][1]["done"] == ["schema"]


# The builder revises the imported plan: what the previous builder merged is that work, whatever id
# the revised split gives it, and a revision that edits the merged worker itself keeps it as it was.
@pytest.mark.parametrize("split, states, done, kept", [
    pytest.param([{"id": "ui", "title": "UI"}], ["merged", "queued"], ["schema"], ["schema"], id="omitted"),
    pytest.param([{"id": "schema", "title": "Schema v2", "files": ["src/audit.py"]}, {"id": "ui", "title": "UI"}],
                 ["merged", "queued"], ["schema"], ["schema"], id="edited"),
    pytest.param([{"id": "tables", "title": "Schema"}, {"id": "ui", "title": "UI"}], ["merged", "queued"],
                 ["tables"], [], id="renamed", marks=pytest.mark.variant(
                     "merged work under a new id must still show merged, and is not carried in again under its "
                     "old id: keeping by id alone passes edited and fails here")),
])
def test_inherited_work_follows_the_task_when_a_revision_changes_its_id(db, session, monkeypatch, split, states,
                                                                         done, kept):
    boss, _ = session
    view = {**VIEW, "split": [{"id": "schema", "title": "Schema"}, {"id": "ui", "title": "UI"}]}
    block = {**ownership("build"), "last_release": {"by": {"id": "u_jon", "name": "Jon"}, "at": 1796000200,
                                                    "note": None, "done": ["schema"], "branches": [],
                                                    "reason": None}}
    pid = po.import_plan(db, DOC, view, block, root_id=boss.id)
    po.apply_ownership(db, pid, block)          # a sync keeps the block, the previous builder's release with it
    monkeypatch.setattr(plans, "_library_draft", lambda *a, **kw: None)     # the Library opens its draft
    plans.start_draft(db, pid, author=plan_docs.PERSON)
    reply = plans.propose(db, boss, PLAN, split=split, plan_id=pid)
    assert reply.get("kept_inherited", []) == kept
    assert [t["state"] for t in plans.doc_tasks(db, DOC)] == states
    # The revision approved and built (version 2): the progress the Library reads, and a release's done,
    # follow it too.
    db.conn.execute("UPDATE plan_versions SET state='archived' WHERE plan_id=?", (pid,))
    db.conn.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at,"
                    " built_at, library_rev) VALUES (?, 2, ?, 'building', ?, 1.0, 1.0, 1.0, 4)",
                    (pid, plans.get(db, pid)["rev"], plan_docs.PERSON))
    assert [w["state"] for w in plan_progress.body(db, pid, 1)["workers"]] == states
    sent = []

    def call(method, path, body=None, **kw):
        sent.append((path.rsplit("/", 1)[1], body))
        return 200, {"ownership": ownership("release") if path.endswith("/release") else block}
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "_signed_in_first", lambda *_: "u_priya")
    po.release_build(db, pid, push=False)
    assert sent[-1][0] == "release" and sent[-1][1]["done"] == done


class Crash(BaseException):
    """brindle stopping between two steps of a Build (not an error it handles)."""


@pytest.fixture
def board(db, session, monkeypatch):
    """The Library's side of a Build, replayed from the contract fixtures: the design (with the
    plan's repository key) and the build route, which claims once and answers a repeat by the
    builder at the same revision with the claim it holds (spec 5.2). Sessions are recorded."""
    boss, started = session
    line = type("Board", (), {})()
    line.calls, line.sessions, line.me, line.rev = [], [], "u_priya", 3     # who presses Build, at which rev
    reply = json.loads((FIXTURES / "build.reply.json").read_text())
    line.claim = reply["body"]["ownership"]["build"]["at"]

    def call(method, path, body=None, **kw):
        line.calls.append((method, path))
        if (method, path) == ("GET", f"/analysis-docs/{DOC}/design"):
            return 200, {**{k: v for k, v in VIEW.items() if k != "title"}, "rev": line.rev}
        if (method, path) == ("GET", f"/analysis-docs/{DOC}"):       # the title and key are on the doc's detail
            return 200, {"id": DOC, "title": VIEW["title"], "repo_key": KEY}
        assert (method, path, body) == ("POST", f"/analysis-docs/{DOC}/design/ownership/build", {"rev": line.rev})
        block = reply["body"]["ownership"]
        builder = {**block["build"]["by"], "id": line.me}
        return reply["status"], {"ownership": {**block, "owner": {**block["owner"], "id": line.me},
                                               "build": {**block["build"], "by": builder, "rev": line.rev}}}

    def start_session(db_, repo_root):
        root = Agent(f"sup{len(line.sessions) + 1}", boss.workspace_id, "supervisor", "claude", None, "interactive",
                     "idle", "%2", None, time.time(), headless=1)
        db_.add_agent(root)
        line.sessions.append(root.id)
        return root.id

    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "_account", lambda client=None, store=None: (line.me, "org_1"))
    monkeypatch.setattr(po, "repo_key_of", lambda root, org, **kw: KEY if root == db.get_workspace(
        boss.workspace_id).repo_root else None)
    monkeypatch.setattr(po, "_start_session", start_session)
    monkeypatch.setattr(agents, "flush", lambda db_, agent_id: False)
    line.started = started
    return line


def briefs(db, root: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=?", (root,)).fetchone()[0]


@pytest.mark.parametrize("rev, code, marked", [
    pytest.param(4, "as_built", True, id="as-built", marks=pytest.mark.variant(
        "a teammate's plan with no copy here: only the Library's mark says it is as built")),
    pytest.param(4, "as_built", False, id="unmarked", marks=pytest.mark.variant(
        "a Library that doesn't know the mark: only the copy here, released since, says it is as built")),
    pytest.param(3, None, True, id="the-one-built", marks=pytest.mark.variant(
        "the version built before the update can still be picked up: only the as-built one is refused")),
])
def test_an_as_built_version_is_not_built_from_the_board(db, session, board, monkeypatch, rev, code, marked):
    """Its owner updated the plan as built, so version 4 only records version 3's build."""
    real = po._read_design
    monkeypatch.setattr(po, "_read_design", lambda doc_id, tail="", **kw: real(doc_id, **kw) if tail else {
        **real(doc_id, **kw), "rev": 4, **({"as_built": True, "versions": [
            {"version": 1, "rev": 3, "as_built": False}, {"version": 2, "rev": 4, "as_built": True}]} if marked else {})})
    if not marked:
        pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=session[0].id)
        db.conn.execute("UPDATE plan_versions SET library_rev=4, as_built_commit='abc' WHERE plan_id=?", (pid,))
        db.conn.execute("UPDATE plans SET state='taken' WHERE id=?", (pid,))
    held = db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
    if code is None:
        assert po.build_from_board(db, DOC, rev)["plan_id"]
        return
    with pytest.raises(ServiceError) as e:
        po.build_from_board(db, DOC, rev)
    assert e.value.code == code and "POST" not in [method for method, _ in board.calls]
    assert board.sessions == [] and db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == held


@pytest.mark.parametrize("stops_in", [pytest.param("_start_session", marks=pytest.mark.variant(
    "claimed, no session yet, and Build pressed again with no sync in between: the repeat must reuse the claim; "
    "the waits-for-the-person test reaches the same lines only after a sync has run")),
    pytest.param("import_plan", marks=pytest.mark.variant(
    "claimed and its session started, never imported: the repeat must import into that session, not start a "
    "second one or claim again; the sync's resume of the same stop goes through at_sync, not the Build")),
    pytest.param("_brief", marks=pytest.mark.variant(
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


@pytest.mark.parametrize("stops_in", ["import_plan", pytest.param("_brief", marks=pytest.mark.variant(
    "imported, never briefed: the resume goes through at_sync on the plan, not the orphan supervisor pass"))])
def test_a_build_stopped_after_its_claim_is_resumed_by_the_next_sync(db, board, monkeypatch, stops_in):
    real, replay = getattr(po, stops_in), ad._call
    held = {}

    def call(method, path, body=None, **kw):      # the design's ownership block names the claim it holds
        status, resp = replay(method, path, body, **kw)
        if method == "POST":
            held.update(resp["ownership"])
        return status, ({**resp, "ownership": held} if method == "GET" and held else resp)

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, stops_in, real)
        raise Crash
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, stops_in, crash_once)
    with pytest.raises(Crash):
        po.build_from_board(db, DOC, 3)
    if stops_in == "import_plan":
        po.resume_imports(db)
    else:
        pid = db.conn.execute("SELECT id FROM plans WHERE library_doc_id=?", (DOC,)).fetchone()[0]
        po.at_sync(db, pid, {"rev": 3, "ownership": held})
    pid, root = db.conn.execute("SELECT id, root_id FROM plans WHERE library_doc_id=?", (DOC,)).fetchone()
    assert board.sessions == [root] and briefs(db, root) == 1
    assert db.conn.execute("SELECT i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id "
                           "WHERE i.agent_id=? AND p.plan_id=?", (root, pid)).fetchone()["sender_id"] is None
    po.resume_imports(db)                        # nothing left to resume: nothing done twice
    po.at_sync(db, pid, {"rev": 3, "ownership": held})
    assert (len(board.sessions), briefs(db, root)) == (1, 1)


@pytest.mark.variant("a Build stopped before it made its supervisor: no background pass may start a paid session; "
                     "the other resume tests all have a supervisor to resume into")
def test_a_build_stopped_before_its_supervisor_waits_for_the_person_to_press_build(db, board, monkeypatch):
    held, real, replay = {}, po._start_session, ad._call

    def call(method, path, body=None, **kw):      # the design's ownership block names the claim it holds
        status, resp = replay(method, path, body, **kw)
        if method == "POST":
            held.update(resp["ownership"])
        return status, ({**resp, "ownership": held} if method == "GET" and held else resp)

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, "_start_session", real)
        raise Crash
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "_start_session", crash_once)
    with pytest.raises(Crash):
        po.build_from_board(db, DOC, 3)
    # The background: the supervisor pass, and the step each sync and ownership answer runs on the block.
    po.resume_imports(db)
    po.resume_import(db, DOC, held)
    # No session started and nothing imported: the card shows the build claimed by this account, not started.
    assert board.sessions == [] and held["build"]["state"] == "claimed" and held["build"]["by"]["id"] == board.me
    assert db.conn.execute("SELECT COUNT(*) FROM plans WHERE library_doc_id=?", (DOC,)).fetchone()[0] == 0
    # The person presses Build again: the claim the server holds, one session, briefed once.
    got = po.build_from_board(db, DOC, 3)
    assert board.sessions == [got["session"]] and briefs(db, got["session"]) == 1
    origin = json.loads(db.conn.execute("SELECT origin FROM plans WHERE id=?", (got["plan_id"],)).fetchone()[0])
    assert origin["built_at"] == board.claim


@pytest.mark.parametrize("closes", [
    pytest.param("session", marks=pytest.mark.variant(
        "the session dismissed: a closed import is never resurrected by a sync; since the explicit closed-import "
        "check went, this guards it through the builder lookup alone")),
    pytest.param("plan", marks=pytest.mark.variant(
        "the plan closed with its session still live: that supervisor holds a plan, so no resume may import into "
        "it again; the session row covers a dismissed supervisor")),
])
def test_a_sync_leaves_closed_an_imported_build_whose_session_the_person_closed(db, board, closes):
    got = po.build_from_board(db, DOC, 3)
    pid, root = got["plan_id"], got["session"]
    if closes == "session":
        db.conn.execute("UPDATE agents SET dismissed_at=? WHERE id=?", (time.time(), root))
    else:
        db.conn.execute("UPDATE plans SET state=? WHERE id=?", (plans.CLOSED, pid))
    po.at_sync(db, pid, {"rev": 3, "ownership": got["ownership"]})       # the claim is still this account's
    po.resume_imports(db)
    assert board.sessions == [root]
    assert db.conn.execute("SELECT COUNT(*) FROM plans WHERE library_doc_id=?", (DOC,)).fetchone()[0] == 1


def released(db, first):
    db.conn.execute("UPDATE plans SET state=? WHERE id=?", (po.TAKEN, first["plan_id"]))


def closed_session(db, first):
    db.update_agent(first["session"], dismissed_at=time.time())


@pytest.mark.parametrize("first_by, since", [
    pytest.param("u_priya", released, marks=pytest.mark.variant(
        "this account's own released (taken) copy of the revision must not stop the later Build's resume")),
    pytest.param("u_jon", closed_session, marks=pytest.mark.variant(
        "another account's import of the revision, closed, must not stop the later Build's resume")),
])
def test_a_released_copy_does_not_stop_the_resume_of_a_later_build(db, board, monkeypatch, first_by, since):
    board.me = first_by
    first = po.build_from_board(db, DOC, 3)
    since(db, first)
    board.me = "u_priya"
    held, real, replay = {}, po.import_plan, ad._call

    def call(method, path, body=None, **kw):      # the design's ownership block names the claim it holds
        status, resp = replay(method, path, body, **kw)
        if method == "POST":
            held.update(resp["ownership"])
        return status, ({**resp, "ownership": held} if method == "GET" and held else resp)

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, "import_plan", real)
        raise Crash
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "import_plan", crash_once)
    with pytest.raises(Crash):                    # Build pressed on the same revision: claimed, its supervisor made
        po.build_from_board(db, DOC, 3)
    later = board.sessions[-1]
    po.resume_imports(db)
    # Resumed: the plan imported into the supervisor that Build made and briefed once; no session started.
    pid = db.conn.execute("SELECT id FROM plans WHERE root_id=?", (later,)).fetchone()
    assert pid is not None and board.sessions == [first["session"], later] and briefs(db, later) == 1
    assert pid[0] != first["plan_id"]


def closed_plan(db, first):
    db.conn.execute("UPDATE plans SET state=? WHERE id=?", (plans.CLOSED, first["plan_id"]))


@pytest.mark.parametrize("since", [
    pytest.param(closed_plan, id="plan", marks=pytest.mark.variant(
        "regression: an earlier import of the revision this account closed stopped the resume of a later Build; the "
        "fix deletes that check, so no line is left that only this row reaches")),
    pytest.param(closed_session, id="session", marks=pytest.mark.variant(
        "this account's earlier import closed by dismissing its session, not by closing the plan: the other half "
        "of the old closed-import check")),
])
def test_a_closed_import_does_not_stop_the_resume_of_a_later_build(db, board, monkeypatch, since):
    first = po.build_from_board(db, DOC, 3)      # this account's import of revision 3, then closed by the person
    since(db, first)
    held, real, replay = {}, po.import_plan, ad._call

    def call(method, path, body=None, **kw):      # the design's ownership block names the claim it holds
        status, resp = replay(method, path, body, **kw)
        if method == "POST":
            held.update(resp["ownership"])
        return status, ({**resp, "ownership": held} if method == "GET" and held else resp)

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, "import_plan", real)
        raise Crash
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(po, "import_plan", crash_once)
    with pytest.raises(Crash):                    # Build pressed again on revision 3: its supervisor made, no import
        po.build_from_board(db, DOC, 3)
    later = board.sessions[-1]
    po.resume_imports(db)
    # Resumed into the supervisor that Build made, briefed once; the closed import stays closed, no session started.
    pid = db.conn.execute("SELECT id FROM plans WHERE root_id=?", (later,)).fetchone()
    assert pid is not None and board.sessions == [first["session"], later] and briefs(db, later) == 1
    assert pid[0] != first["plan_id"]
    po.resume_imports(db)                        # nothing left to resume: nothing done twice
    assert (len(board.sessions), briefs(db, later)) == (2, 1)


def closed(db, board, pid, root):
    db.update_agent(root, dismissed_at=time.time())


def other_account(db, board, pid, root):
    board.me = "u_jon"


def newer_revision(db, board, pid, root):
    board.rev = 4


def taken(db, board, pid, root):
    db.conn.execute("UPDATE plans SET state=? WHERE id=?", (po.TAKEN, pid))


def _clause(since, why):
    return pytest.param(since, marks=pytest.mark.variant(f"guards _imported's {why}, one clause of one SQL query"))


@pytest.mark.parametrize("since", [
    _clause(closed, "session-not-closed check"),
    _clause(other_account, "owner check: one account never gets another's plan"),
    _clause(newer_revision, "revision check"),
    _clause(taken, "live-state check (taken is not live)"),
])
def test_a_later_build_imports_afresh_when_the_earlier_import_cant_be_resumed(db, board, since):
    first = po.build_from_board(db, DOC, 3)
    since(db, board, first["plan_id"], first["session"])
    got = po.build_from_board(db, DOC, board.rev)
    # Not the earlier plan and session handed back: a plan of its own, briefed in a new session.
    assert got["plan_id"] != first["plan_id"] and board.sessions == [first["session"], got["session"]]
    assert db.conn.execute("SELECT root_id FROM plans WHERE id=?", (got["plan_id"],)).fetchone()[0] == got["session"]
    assert briefs(db, got["session"]) == 1


@pytest.mark.variant("guards _imported's live-state clause: a plan revised after its Build is still the build")
def test_build_pressed_while_the_builder_revises_the_imported_plan_hands_back_that_plan(db, board):
    first = po.build_from_board(db, DOC, 3)
    plans.start_draft(db, first["plan_id"], author="person")         # revised after its Build (use case 25)
    assert plans.get(db, first["plan_id"])["state"] != "approved"
    got = po.build_from_board(db, DOC, 3)
    assert (got["plan_id"], got["session"], board.sessions) == (first["plan_id"], first["session"],
                                                                [first["session"]])


def test_board_build_of_a_live_plan_written_here_claims_nothing(db, board, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, DECISIONS, plan_id=waiting_draft(db))["id"]
    db.conn.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (DOC, pid))     # it is shared
    with pytest.raises(ServiceError) as e:
        po.build_from_board(db, DOC, 3)
    assert (e.value.http_status, e.value.code) == (409, po.CONFLICT)
    assert board.calls == [] and board.sessions == []

    # An approved copy survives removal of the supervisor, but can't host a build.
    db.conn.execute("UPDATE plans SET state='approved' WHERE id=?", (pid,))
    db.delete_agent(boss.id)
    rebuilt = po.build_from_board(db, DOC, 3)
    assert rebuilt["plan_id"] != pid and board.sessions == [rebuilt["session"]]


def test_build_without_a_checkout_of_the_plans_repository_claims_nothing(db, board, monkeypatch):
    monkeypatch.setattr(po, "repo_key_of", lambda root, org, **kw: "b" * 64)
    with pytest.raises(ServiceError) as e:
        po.build_from_board(db, DOC, 3)
    assert (e.value.http_status, e.value.code) == (409, po.NOT_CLONED)
    assert board.calls == [("GET", f"/analysis-docs/{DOC}/design"), ("GET", f"/analysis-docs/{DOC}")]
    assert board.sessions == []
