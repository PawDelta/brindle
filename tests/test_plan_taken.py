"""A local copy of a shared plan its person no longer owns (docs/design/plan-ownership-spec.md, w7):
the author's copy, once someone else owns the plan, becomes ``taken`` and cannot be built; a
build given up records the work done (F4); the owner's first sync; the author's picks (F1)."""

import json
import time
from pathlib import Path

import pytest

from brindle import agents, plan_docs, plan_progress, plans, visual_offers, workspaces
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.db import Agent, Task
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, shared_docs
from brindle.service.errors import ServiceError
from conftest import sh
from test_plans import DECISIONS, PLAN, _shared, session  # noqa: F401 - session is a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
SCHEMA = [{"id": "schema", "title": "Schema"}]


def ownership(name: str) -> dict:
    """The ownership block of a server reply fixture (``take``: Priya owns the plan)."""
    return json.loads((FIXTURES / f"{name}.reply.json").read_text())["body"]["ownership"]


def approved_shared_plan(db, boss, split=SCHEMA) -> str:
    """A plan written on this machine, approved here and linked to its Library document."""
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=split)["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    return pid


def mine(block: dict) -> dict:
    """``block`` with this machine's account (the share's, ``me``) as its owner and builder."""
    me = {"id": "me", "name": "Me"}
    return {**block, "owner": {**block["owner"], **me},
            **({"build": {**block["build"], "by": me}} if block.get("build") else {})}


def built_here(db, boss, split=SCHEMA) -> str:
    """A shared plan this machine builds, under the claim the Library holds for it."""
    pid = approved_shared_plan(db, boss, split)
    plans.build(db, pid, 1, approval=PERSON_IN_APP)
    po.apply_ownership(db, pid, mine(ownership("build")))
    return pid


def test_authors_copy_cannot_be_built_once_someone_else_owns_the_plan(db, session):
    boss, started = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))          # a sync learns Priya owns it now
    assert plans.get(db, pid)["state"] == po.TAKEN
    with pytest.raises(ServiceError):
        plans.build(db, pid, 1, approval=PERSON_IN_APP)
    with pytest.raises(ServiceError):
        plans.start_draft(db, pid, author="person")         # nor revised
    with pytest.raises(ServiceError):
        plans.cancel(db, pid, plans.get(db, pid)["rev"], person=True)     # nor withdrawn
    assert started == []


def test_authors_copy_comes_back_once_the_plan_is_handed_back(db, session, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))
    # Assigned back to this account: the background pass reads a taken copy's design (sync_open).
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        200, {"rev": 1, "ownership": mine(ownership("take"))}))
    po.refresh_taken(db)
    assert plans.get(db, pid)["state"] == "open"            # the state it left
    assert plans.build(db, pid, 1, approval=PERSON_IN_APP)["started"]


@pytest.mark.variant("fails on base: an answer without the block (a sign-off's) dropped owner and build, "
                     "so progress lost its claim; the lines are covered, the kept values are checked only here")
def test_a_sync_keeps_the_ownership_block_it_last_read(db, session):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    shared_docs._remember(db, pid, {"rev": 1, "ownership": ownership("progress")})
    shared_docs._remember(db, pid, {"rev": 1})      # an answer without the block, as a sign-off's
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert plan_progress.claim_of(review) == ownership("progress")["build"]["at"]   # progress still has its claim


@pytest.mark.variant("F1, fails on base: the votes an approval casts (the pick, else the supervisor's) are "
                     "checked only here; other approvals of shared plans run the lines without looking at them")
@pytest.mark.parametrize("route", ["decide", "approve_version"])
def test_approving_a_shared_plan_casts_its_picks_as_the_authors_votes(db, session, monkeypatch, route):
    boss, _ = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    two = [*DECISIONS, {**DECISIONS[0], "id": "d2", "title": "Who edits them", "mine": "repo"}]
    pid = plans.propose(db, boss, PLAN, two)["id"]
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    if route == "decide":
        plans.decide(db, pid, 1, True, picks={"d1": "repo"}, approval=PERSON_IN_APP)
    else:               # a frozen version approved in the app: no picks, so the supervisor's
        plans.approve_version(db, pid, 1, approval=PERSON_IN_APP)
    # What the sync sends as votes (F1): the person's pick, and the supervisor's where they picked none.
    d1 = "repo" if route == "decide" else DECISIONS[0]["mine"]
    assert plan_docs.confirmed(db, plans.get(db, pid)) == {"d1": d1, "d2": "repo"}


class Crash(BaseException):
    """brindle stopping between two steps of a Release (not an error it handles)."""


@pytest.fixture
def library(monkeypatch):
    """The Library's ownership routes, replayed from the contract fixtures; each call recorded.
    ``build`` and ``sync`` answer with this machine's account as the owner."""
    calls = []
    assigned = ownership("assign")      # dated after the claim it follows here (the fixture's comes before it)
    assigned = {**assigned, "owner": {**assigned["owner"], "since": 1796000500},
                "assigned": {**assigned["assigned"], "at": 1796000500}}
    replies = {"release": ownership("release"), "assign": assigned, "build": mine(ownership("build")),
               "sync": mine(ownership("sync")), "progress": mine(ownership("progress"))}

    def call(method, path, body=None, **kw):
        calls.append((method, path.rsplit("/", 1)[1], body))
        if path.endswith("/design/sign-offs"):
            return 200, {"rev": 1, "reviewers": [], "policy_reviewers": [],
                         "sign_offs": [{"sub": "me", "rev": 1, "at": 5.0}]}
        return 200, {"ownership": replies[path.rsplit("/", 1)[1]]}

    monkeypatch.setattr(ad, "_call", call)
    return calls


def taken_events(db, pid) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM plan_history_events WHERE plan_id=? AND event_key LIKE 'taken:%'",
                           (pid,)).fetchone()[0]


@pytest.mark.variant("released on the server, never marked here (the recovery table's middle step): releasing "
                     "again must send the same request, which the server answers as a repeat, and mark it once")
def test_a_release_stopped_between_steps_is_finished_by_releasing_again(db, session, library, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    real = po.apply_ownership

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, "apply_ownership", real)
        raise Crash
    monkeypatch.setattr(po, "apply_ownership", crash_once)
    with pytest.raises(Crash):
        po.release(db, "doc", "Half done.")
    po.release(db, "doc", "Half done.")
    assert plans.get(db, pid)["state"] == po.TAKEN and taken_events(db, pid) == 1
    assert library == [("POST", "release", {"note": "Half done.", "done": [], "branches": []})] * 2


GIT = "git -c user.name=t -c user.email=t@example.com"


@pytest.fixture
def checkout(session, tmp_path, monkeypatch):
    """The session's checkout (the session fixture's workspace: ``tmp_path`` on ``main``) as a
    real repository with an ``origin``; agents are stopped without a pane."""
    origin = tmp_path / "origin.git"
    sh(f"git init -q --bare -b main {origin} && git init -q -b main && echo origin.git >> .git/info/exclude", tmp_path)
    sh(f"{GIT} commit -q --allow-empty -m init && git remote add origin {origin} && git push -q -u origin main",
       tmp_path)
    monkeypatch.setattr(agents, "_stop", lambda db_, a: None)
    return tmp_path


def launch(db, pid: str, wid: str, root: Path):
    """Worker ``wid`` of plan ``pid`` as brindle starts one: its task given no branch, its own
    worktree on a branch made at launch, one commit there."""
    ws = workspaces.create(db, str(root), f"plan-{wid}", "main", fetch=False, run_setup=False).workspace
    sh(f"echo {wid} > {wid}.txt && git add -A && {GIT} commit -qm {wid}", Path(ws.path))
    db.add_agent(Agent(f"a_{wid}", ws.id, "developer", "claude", "boss", "assign", "processing", "%3", None,
                       time.time()))
    db.add_task(Task(f"t_{wid}", str(root), f"a_{wid}", "boss", "ws1", "developer", wid, "assign", 1, None, None,
                     None, None, "started", time.time()))
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?,?,?)", (pid, wid, f"t_{wid}"))
    return ws


def merge_and_clean_up(db, ws, wid: str) -> None:
    """Worker ``wid``'s branch squash-merged into the session branch, then its workspace removed."""
    workspaces.merge_back(db, ws, squash=True)
    db.update_task(f"t_{wid}", state="merged")
    workspaces.remove(db, db.get_workspace(ws.id))


@pytest.mark.parametrize("push", [True, pytest.param(False, marks=pytest.mark.variant(
    "released as unfinished: a squash merge not on the remote is sent as an unpushed branch, never as done"))])
def test_a_build_given_up_records_only_merges_that_reached_the_remote(db, session, library, checkout, push):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "abc"])
    a, b, c = (launch(db, pid, w, checkout) for w in "abc")
    merge_and_clean_up(db, a, "a")
    sh("git push -q origin main", checkout)             # worker a's squash commit reached the remote
    merge_and_clean_up(db, b, "b")                      # worker b's only on this machine's session branch
    sh(f"git push -q origin {c.branch}", checkout)
    workspaces.remove(db, db.get_workspace(c.id))       # worker c stopped from elsewhere: its branch stays
    assert [db.get_workspace(w.id) for w in (a, b, c)] == [None] * 3
    # Worker b's merge isn't on the remote: the release offers to push the session branch first.
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert (e.value.code, e.value.to_json()["error"]["workers"], library) == (po.UNPUSHED, ["b"], [])
    po.release(db, "doc", push=push)
    unfinished_b = [] if push else [{"worker": "b", "name": b.branch, "pushed": False}]
    assert library[-1][2] == {"done": ["a", "b"] if push else ["a"],
                              "branches": [*unfinished_b, {"worker": "c", "name": c.branch, "pushed": True}]}
    assert plans.get(db, pid)["state"] == po.TAKEN


def test_a_release_that_stops_a_worker_and_then_stops_names_its_branch_when_repeated(db, session, library,
                                                                                    checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert e.value.code == po.TASK_RUNNING and library == [] and db.get_workspace(ws.id) is not None
    with pytest.raises(ServiceError) as e:      # an assign it can't send stops nothing
        po.assign(db, "doc", "", stop_workers=True)
    assert e.value.code == "invalid_request" and db.get_workspace(ws.id) is not None
    real = po._server

    def crash_once(*a, **kw):           # brindle stops after stopping the worker, before the release
        monkeypatch.setattr(po, "_server", real)
        raise Crash
    monkeypatch.setattr(po, "_server", crash_once)
    with pytest.raises(Crash):
        po.release(db, "doc", stop_workers=True)
    assert db.get_workspace(ws.id) is None and sh(f"git branch --list {ws.branch}", checkout)
    po.release(db, "doc")
    assert library[-1][2]["branches"] == [{"worker": "schema", "name": ws.branch, "pushed": False}]
    assert plans.get(db, pid)["state"] == po.TAKEN


def test_assigning_a_build_held_here_to_a_teammate_sends_the_work_done(db, session, library, checkout):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    a, b = launch(db, pid, "a", checkout), launch(db, pid, "b", checkout)
    merge_and_clean_up(db, a, "a")
    sh(f"git push -q origin main && git push -q origin {b.branch}", checkout)
    workspaces.remove(db, db.get_workspace(b.id))
    po.assign(db, "doc", "u_jon")
    assert library[-1] == ("POST", "assign", {"to": "u_jon", "done": ["a"],
                                              "branches": [{"worker": "b", "name": b.branch, "pushed": True}]})
    assert plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.parametrize("answer", ["claims", "claimed", "offline"])
def test_building_a_shared_plan_written_here_claims_it_on_the_library(db, session, library, monkeypatch, answer):
    boss, started = session
    pid = approved_shared_plan(db, boss)
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    replay = ad._call

    def call(method, path, body=None, **kw):
        if answer == "claimed" and path.endswith("/ownership/build"):
            reply = json.loads((FIXTURES / "build.claimed.json").read_text())     # Priya holds it
            return reply["status"], reply["body"]
        if answer == "offline" and path.endswith("/ownership/build") and not library:
            library.append(("POST", "build (unreachable)", body))
            raise auth.TransportError("no route", network=auth.NETWORK_OFFLINE)
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", call)
    if answer == "claimed":     # the Library's refusal refuses the Build: nothing is built here
        with pytest.raises(ServiceError) as e:
            plans.build(db, pid, 1, approval=PERSON_IN_APP)
        assert e.value.code == po.CLAIMED and plans.get(db, pid)["state"] == "open" and started == []
        return
    assert plans.build(db, pid, 1, approval=PERSON_IN_APP)["started"]
    if answer == "offline":     # built without the claim; the next sync claims it
        po.at_sync(db, pid, {"rev": 1, "ownership": mine(ownership("sync"))})
    assert ("POST", "build", {"rev": 1}) in library
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert plan_progress.builder_of(review) == "me"


def test_a_sync_read_before_a_release_landed_leaves_the_build_released(db, session, library):
    boss, _ = session
    pid = built_here(db, boss)
    view = {"rev": 1, "ownership": mine(ownership("progress"))}     # the sync's GET: this machine builds it
    po.release(db, "doc")                                          # a Release lands before the sync goes on
    shared_docs._remember(db, pid, view)
    po.at_sync(db, pid, view)
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert (plans.get(db, pid)["state"], review["owner"], plan_progress.claim_of(review)) == (po.TAKEN, None, None)
    assert library[-1][1] == "release"                             # and nothing was sent after it


def test_release_of_a_plan_awaiting_its_owners_sync_claims_the_build_here_first(db, session, library, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    plans.build(db, pid, 1, approval=PERSON_IN_APP)      # built here before the release of ownership
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    po.apply_ownership(db, pid, {**mine(ownership("take")), "awaiting_owner_sync": True})
    monkeypatch.setattr(po, "share_repo_key", lambda p, **kw: "a" * 64)
    po.release(db, "doc")
    # The approval's sign-off, the claim and its progress, the sync, and only then the build given up.
    assert [(m, a) for m, a, _ in library] == [("POST", "sign-offs"), ("POST", "build"), ("PUT", "progress"),
                                               ("POST", "sync"), ("POST", "release")]
    assert library[1][2] == {"rev": 1} and library[3][2] == {"repo_key": "a" * 64}
    assert plans.get(db, pid)["state"] == po.TAKEN
