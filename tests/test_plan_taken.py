"""A local copy of a shared plan its person no longer owns (docs/design/plan-ownership-spec.md, w7):
the author's copy, once someone else owns the plan, becomes ``taken`` and cannot be built; a
build given up records the work done (F4); the owner's first sync; the author's picks (F1)."""

import json
import time
from pathlib import Path

import pytest

from brindle import plan_docs, plan_progress, plans, visual_offers
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.db import Agent, Task, Workspace
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs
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


def test_authors_copy_comes_back_once_the_plan_is_handed_back(db, session):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))
    po.apply_ownership(db, pid, mine(ownership("take")))    # assigned back to this account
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
def test_approving_a_shared_plan_casts_its_picks_as_the_authors_votes(db, session, monkeypatch):
    boss, _ = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    two = [*DECISIONS, {**DECISIONS[0], "id": "d2", "title": "Who edits them", "mine": "repo"}]
    pid = plans.propose(db, boss, PLAN, two)["id"]
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    plans.decide(db, pid, 1, True, picks={"d1": "repo"}, approval=PERSON_IN_APP)
    # What the sync sends as votes (F1): the person's pick, and the supervisor's where they picked none.
    assert plan_docs.confirmed(db, plans.get(db, pid)) == {"d1": "repo", "d2": "repo"}


class Crash(BaseException):
    """brindle stopping between two steps of a Release (not an error it handles)."""


@pytest.fixture
def library(monkeypatch):
    """The Library's ownership routes, replayed from the contract fixtures; each call recorded.
    ``build`` and ``sync`` answer with this machine's account as the owner."""
    calls = []
    replies = {"release": ownership("release"), "build": mine(ownership("build")),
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


def test_releasing_a_build_with_a_worker_running_is_refused_unless_it_is_stopped(db, session, library, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    db.add_task(Task("t1", "/r", "boss", "boss", "ws1", "developer", "Schema", "headless", 1, "feat/schema",
                     None, None, None, "started", time.time()))
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?, 'schema', 't1')", (pid,))
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert e.value.code == po.TASK_RUNNING and library == []
    stopped = []
    monkeypatch.setattr(plans, "_remove_started", lambda db_, task: stopped.append(task.id))
    monkeypatch.setattr(plans, "_task_state", lambda db_, task: "cancelled" if stopped else "working")
    po.release(db, "doc", stop_workers=True)
    assert stopped == ["t1"] and plans.get(db, pid)["state"] == po.TAKEN


@pytest.fixture
def remote(tmp_path):
    """The session's checkout (the session fixture's workspace, ``tmp_path`` on ``main``) with an
    ``origin``: worker a's merge pushed, worker b's merged here only, worker c's branch pushed."""
    origin = tmp_path / "origin.git"
    sh(f"git init -q --bare -b main {origin} && git init -q -b main", tmp_path)
    git = "git -c user.name=t -c user.email=t@example.com"
    sh(f"{git} commit -q --allow-empty -m a && git remote add origin {origin} && git push -q -u origin main", tmp_path)
    shas = {"a": sh("git rev-parse HEAD", tmp_path)}
    sh(f"git checkout -q -b feat/c && {git} commit -q --allow-empty -m c && git push -q origin feat/c"
       f" && git checkout -q main && {git} commit -q --allow-empty -m b", tmp_path)
    shas["b"] = sh("git rev-parse HEAD", tmp_path)
    return shas


def worker(db, pid, wid: str, state: str, branch: str, sha: str | None = None) -> None:
    """Worker ``wid``'s task in its own workspace: merged at ``sha``, or left on ``branch``."""
    db.add_workspace(Workspace(f"ws_{wid}", "/r", wid, "worktree", branch, "main", f"/r/{wid}", None, wid, time.time()))
    if sha:
        db.add_agent(Agent(f"a_{wid}", f"ws_{wid}", "developer", "claude", "boss", "headless", "done", "%3", None,
                           time.time()))
        db.set_merged(f"ws_{wid}", sha)
    db.add_task(Task(f"t_{wid}", "/r", f"a_{wid}", "boss", "ws1", "developer", wid, "headless", 1, branch, None, None,
                     None, state, time.time()))
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?,?,?)", (pid, wid, f"t_{wid}"))


@pytest.mark.parametrize("push", [False, pytest.param(True, marks=pytest.mark.variant(
    "pushes the session branch first: worker b's merge then counts done"))])
def test_a_build_given_up_records_only_merges_that_reached_the_remote(db, session, library, remote, push):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "abc"])
    worker(db, pid, "a", "merged", "feat/a", remote["a"])
    worker(db, pid, "b", "merged", "feat/b", remote["b"])
    worker(db, pid, "c", "started", "feat/c")          # its worker is gone: stopped, its branch kept
    # Worker b's merge is only on this machine's session branch: the release offers to push it first.
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert (e.value.code, e.value.to_json()["error"]["workers"], library) == (po.UNPUSHED, ["b"], [])
    po.release(db, "doc", push=push)
    unfinished_b = [] if push else [{"worker": "b", "name": "feat/b", "pushed": False}]
    assert library[-1][2] == {"done": ["a", "b"] if push else ["a"],
                              "branches": [*unfinished_b, {"worker": "c", "name": "feat/c", "pushed": True}]}
    assert plans.get(db, pid)["state"] == po.TAKEN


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
