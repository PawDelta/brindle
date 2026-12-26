"""The question which task a plan is (task_plan_questions): worked out by the daemon's background
pass when a plan or a task is new, read by the app from this machine alone."""

import contextlib
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import bus, inbox_team, plan_ownership, task_plan_questions
from brindle import task_plan_suggestions as suggestions
from brindle.daemon import lifecycle, routes_actions
from brindle.daemon.app import build_app
from brindle.pro import auth, shared_docs

from test_new_session_speed import _start
from test_task_plan_suggestions import SNAPSHOT, doc, world  # noqa: F401


@pytest.fixture
def daemon(db, world, monkeypatch):  # noqa: F811
    """The daemon's routes and background pass over ``world``. ``away``: the Library can't be reached."""

    class Daemon:
        account, away, reads = "me", False, 0

        def __init__(self):
            self.app = TestClient(build_app("t" * 43), headers={"Authorization": f"Bearer {'t' * 43}"})

        def read_task(self, doc_id, **kw):
            self.reads += 1
            if self.away:
                raise routes_actions.upstream_error(auth.TransportError("no route"))
            if (found := world.library.get(doc_id)) is None:
                raise plan_ownership.refusal(404, {"error": "not_found"})
            return {"version": 1, **found}

        def events(self):
            return [(e["root_id"], e["payload"]["plan_id"]) for e in bus.tail(db, kinds=(task_plan_questions.CHANGED,))]

        def asked(self, plan):
            got = self.app.get(f"/v1/plans/{plan}/task-suggestion")
            assert got.status_code == 200
            return [t["doc"] for t in (got.json()["suggestion"] or {"tasks": []})["tasks"]]

    monkeypatch.setattr(inbox_team, "_seen", {})
    d = Daemon()
    monkeypatch.setattr(shared_docs, "account", lambda store=None: d.account)
    monkeypatch.setattr(plan_ownership, "read_task", d.read_task)
    return d


def given(db, world, doc_id, title, at=5):  # noqa: F811
    """The Inbox feed brings the row for a task David gave me."""
    world.library[doc_id] = doc(doc_id, title)
    feed = {"items": [{"kind": inbox_team.ASSIGNED, "item_key": f"ownership:{doc_id}", "doc_id": doc_id, "title": title,
                       "created_at": at, "by": {"sub": "david"}, "owner": {"sub": "me"}}]}
    assert inbox_team.poll(db, signed=(SimpleNamespace(call=lambda *a, **kw: (200, feed)), "me", "token"))


def test_a_task_given_to_me_asks_the_session_with_the_matching_plan_once(db, world, daemon):  # noqa: F811
    root = world.session("boss")
    plan = world.plan(root)
    other = world.plan(world.session("other"), "Dictation on the phone", number=2)
    task_plan_questions.drain(db)
    given(db, world,"snap", SNAPSHOT)

    lifecycle._ask_plan_tasks()
    inbox_team._seen.clear()                            # a restarted daemon reads the same row again
    given(db, world, "snap", SNAPSHOT)
    reads = daemon.reads
    lifecycle._ask_plan_tasks()
    assert daemon.reads == reads

    assert daemon.events() == [(root, plan)]
    reads = daemon.reads
    assert daemon.asked(plan) == ["snap"] and daemon.asked(other) == []
    assert daemon.reads == reads                        # a read of the plan never asks the Library

    none = f"/v1/plans/{plan}/task-suggestion/none"
    assert daemon.app.post(none, json={"tasks": []}).status_code == 400     # which ones were shown is the answer
    assert daemon.app.post(none, json={"tasks": ["snap"]}).status_code == 204
    assert daemon.asked(plan) == []


def test_an_outage_is_waited_out_until_something_new_happens(db, world, daemon):  # noqa: F811
    plan = world.plan(world.session("boss"))
    task_plan_questions.drain(db)
    daemon.away = True
    given(db, world,"snap", SNAPSHOT)
    task_plan_questions.drain(db)
    reads = daemon.reads

    task_plan_questions.drain(db)
    task_plan_questions.drain(db)
    assert daemon.reads == reads

    daemon.away = False
    bus.publish(db, "visual.published", visual=world.plan(world.session("other"), "Dictation on the phone", number=2))
    task_plan_questions.drain(db)
    assert daemon.asked(plan) == ["snap"]               # owed from the outage


@pytest.mark.parametrize("given_again, failure", [
    pytest.param(True, RuntimeError("no route"), id="given again during an outage"),
    pytest.param(False, SystemExit(), id="the daemon stopped"),
])
def test_unfinished_work_stays_new_without_another_event(
        db, world, daemon, monkeypatch, given_again, failure):  # noqa: F811
    plan = world.plan(world.session("boss"))
    given(db, world, "snap", SNAPSHOT)

    def read_task(doc_id, **kw):
        if given_again:
            given(db, world, "snap", SNAPSHOT, at=6)
        raise failure

    with monkeypatch.context() as m:
        m.setattr(plan_ownership, "read_task", read_task)
        with contextlib.suppress(SystemExit):
            task_plan_questions.drain(db)
    assert daemon.asked(plan) == []

    task_plan_questions.drain(db)

    assert daemon.asked(plan) == ["snap"]


def test_a_task_the_account_lost_is_not_shown_for_any_plan(db, world, daemon):  # noqa: F811
    plan = world.plan(world.session("boss"))
    given(db, world,"snap", SNAPSHOT)
    task_plan_questions.drain(db)
    assert daemon.asked(plan) == ["snap"]
    del world.library["snap"]

    task_plan_questions.work_out(db, world.plan(world.session("other"), SNAPSHOT, number=2))

    assert daemon.asked(plan) == []
    assert daemon.events()[-1][1] == plan               # and the app is told to look again


def test_a_plan_revised_since_is_asked_about_only_once_worked_out_again(db, world, daemon):  # noqa: F811
    plan = world.plan(world.session("boss"))
    given(db, world,"snap", SNAPSHOT)
    task_plan_questions.drain(db)

    with db.tx() as c:
        c.execute("UPDATE plans SET rev=2 WHERE id=?", (plan,))
    bus.publish(db, "visual.plan_changed", visual=plan, rev=2)
    assert daemon.asked(plan) == []                     # what was worked out for revision 1
    task_plan_questions.drain(db)

    assert daemon.asked(plan) == ["snap"] and len(daemon.events()) == 2


def test_nothing_is_answered_for_another_account(db, world, daemon):  # noqa: F811
    plan = world.plan(world.session("boss"))
    given(db, world,"snap", SNAPSHOT)
    task_plan_questions.drain(db)
    assert daemon.asked(plan) == ["snap"]

    daemon.account = "sam"

    assert daemon.asked(plan) == []
    daemon.app.post(f"/v1/plans/{plan}/task-suggestion/none", json={"tasks": ["snap"]})
    daemon.account = "me"
    assert daemon.asked(plan) == ["snap"]               # Sam's answer didn't count for mine


def test_an_answer_worked_out_while_the_account_changed_is_dropped(db, world, daemon, monkeypatch):  # noqa: F811
    plan = world.plan(world.session("boss"))
    world.task("snap", SNAPSHOT)

    def read_task(doc_id, **kw):
        daemon.account = "sam"
        return {"version": 1, **world.library[doc_id]}

    monkeypatch.setattr(plan_ownership, "read_task", read_task)
    task_plan_questions.work_out(db, plan)
    daemon.account = "me"

    assert daemon.asked(plan) == [] and daemon.events() == []


@pytest.mark.parametrize("owner, away, listed, recorded", [
    pytest.param("me", False, False, True, id="mine"),
    pytest.param("sam", False, False, False, id="a teammate's"),
    pytest.param("me", True, False, False, id="can't be checked"),
    pytest.param("me", True, True, True, id="offline, known to be mine"),
])
def test_a_session_started_from_a_task_records_it_off_the_reply(
        db, repo, world, daemon, monkeypatch, owner, away, listed, recorded):  # noqa: F811
    world.library["snap"] = doc("snap", SNAPSHOT, owner=owner)
    if listed:
        suggestions.task_is_mine(db, "me", world.library["snap"])
    daemon.away = away
    later = []
    monkeypatch.setattr(routes_actions, "_spawn", later.append)
    start = routes_actions.start_session
    monkeypatch.setattr(routes_actions, "start_session", lambda db, params, body: start(db, params, {**body, "task": "snap"}))

    root = _start(db, repo, monkeypatch)
    assert daemon.reads == 0                            # answered before the Library was asked anything
    for work in later:
        work()

    rows = db.conn.execute("SELECT root_id, task_doc, account FROM task_link_sessions").fetchall()
    assert [tuple(r) for r in rows] == ([(root, "snap", "me")] if recorded else [])
