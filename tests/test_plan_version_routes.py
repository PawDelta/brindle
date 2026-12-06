"""The app's routes for plan drafts and versions (docs/design/plan-versions.md), through the
real daemon routes: ask for approval, approve, build, start a draft, discard it, and the
reads. Each reply names the plan and revision it answers."""

import asyncio

import pytest
from starlette.testclient import TestClient

from brindle import mcp_server, plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from brindle.service.errors import ServiceError
from test_plans import AUTH, PLAN, TOKEN, messages, session, work  # noqa: F401 - fixtures


@pytest.fixture
def app():
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        yield client


@pytest.fixture
def pid(db, session):
    """A plan the supervisor proposed: an open draft at r1, no version yet."""
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    return mcp_server.propose_plan(PLAN).split()[2]


def ask(db, pid, rev=1):
    return plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP)["version"]


def build_version_1(db, pid):
    n = ask(db, pid)
    plans.approve_version(db, pid, n, approval=PERSON_IN_APP)
    plans.build(db, pid, n, approval=PERSON_IN_APP)
    return n


def test_ask_for_approval_freezes_the_draft_as_version_1(app, db, pid):
    r = app.post(f"/v1/plans/{pid}/versions/ask", json={"rev": 1})

    assert r.status_code == 200, r.json()
    got = r.json()
    assert (got["plan_id"], got["rev"], got["version"], got["phase"]) == (pid, 1, 1, "asking")
    assert got["plan"]["id"] == pid and got["plan"]["phase"] == "asking"
    assert [(v["version"], v["state"], v["latest"], v["asked_by"]) for v in got["plan"]["versions"]] == [
        (1, "asking", True, "person")]
    # A newer revision than the one on screen is refused, the plan untouched.
    assert app.post(f"/v1/plans/{pid}/versions/ask", json={"rev": 7}).status_code == 409
    assert [v["version"] for v in db.plan_versions(pid)] == [1]


def test_approve_version_route_approves_without_building(app, db, pid):
    ask(db, pid)

    r = app.post(f"/v1/plans/{pid}/versions/1/approve", json={})

    assert r.status_code == 200, r.json()
    got = r.json()
    assert (got["plan_id"], got["rev"], got["version"], got["phase"], got["changed"]) == (
        pid, 1, 1, "approved", True)
    assert plans.get(db, pid)["state"] == "open"           # approving releases nothing: Build does
    [summary] = app.get(f"/v1/plans/{pid}/versions").json()["versions"]
    assert (summary["state"], summary["approved_by"]) == ("approved", "person")
    # A second approval (another window) stands and is not made twice.
    assert app.post(f"/v1/plans/{pid}/versions/1/approve", json={}).json()["changed"] is False


def test_build_route_releases_the_held_work_once_the_reply_is_written(app, db, pid, session):
    _, started = session
    asyncio.run(mcp_server.assign("developer", "build the schema", branch="feat/schema", **work(db)))
    assert started == []
    n = ask(db, pid)
    plans.approve_version(db, pid, n, approval=PERSON_IN_APP)

    r = app.post(f"/v1/plans/{pid}/versions/{n}/build", json={})

    assert r.status_code == 200, r.json()
    got = r.json()
    assert (got["plan_id"], got["rev"], got["version"], got["phase"], got["changed"]) == (
        pid, 1, 1, "building", True)
    assert plans.get(db, pid)["state"] == "approved"
    assert started == ["build the schema"]
    # A second Build (another window) finds it building and releases nothing again.
    assert app.post(f"/v1/plans/{pid}/versions/{n}/build", json={}).json()["changed"] is False
    assert started == ["build the schema"]


def test_start_draft_route_pauses_the_building_version(app, db, pid):
    build_version_1(db, pid)

    r = app.post(f"/v1/plans/{pid}/draft", json={})

    assert r.status_code == 200, r.json()
    got = r.json()
    assert (got["plan_id"], got["rev"], got["version"], got["phase"]) == (pid, 2, 1, "paused")
    assert (got["draft_rev"], got["paused"], got["changed"]) == (2, True, True)
    assert got["plan"]["paused"]["version"] == 1
    # The version list has the open draft first, then version 1 (still the latest).
    listed = app.get(f"/v1/plans/{pid}/versions").json()
    assert (listed["plan_id"], listed["rev"]) == (pid, 2)
    assert [(v["version"], v["state"], v["draft"]) for v in listed["versions"]] == [
        (None, "draft", True), (1, "paused", False)]
    # A second start (another window) is that draft, not another one.
    assert app.post(f"/v1/plans/{pid}/draft", json={}).json()["changed"] is False


def test_discard_draft_route_resumes_the_paused_version(app, db, pid):
    build_version_1(db, pid)
    app.post(f"/v1/plans/{pid}/draft", json={})

    r = app.delete(f"/v1/plans/{pid}/draft", params={})

    assert r.status_code == 200, r.json()
    got = r.json()
    assert (got["plan_id"], got["rev"], got["version"], got["phase"], got["resumed"]) == (
        pid, 1, 1, "building", True)
    assert got["discarded"] == [2] and got["plan"]["paused"] is None
    assert app.delete(f"/v1/plans/{pid}/draft").status_code == 409     # nothing left to discard


def test_reads_give_a_version_its_frozen_text_and_every_earlier_one_reads_archived(app, db, pid):
    build_version_1(db, pid)
    plans.start_draft(db, pid, author="person")
    asked = ask(db, pid, 2)
    plans.approve_version(db, pid, asked, approval=PERSON_IN_APP)
    plans.build(db, pid, asked, approval=PERSON_IN_APP)

    listed = app.get(f"/v1/plans/{pid}/versions").json()["versions"]
    assert [(v["version"], v["state"], v["latest"]) for v in listed] == [(2, "building", True), (1, "archived", False)]
    one = app.get(f"/v1/plans/{pid}/versions/1")
    assert one.status_code == 200
    assert (one.json()["plan_id"], one.json()["rev"], one.json()["state"], one.json()["approved_by"]) == (
        pid, 1, "archived", "person")
    assert "Presets per org." in one.json()["markdown"] and one.json()["built_at"] is not None
    assert app.get(f"/v1/plans/{pid}/versions/9").status_code == 404
    assert app.get(f"/v1/plans/{pid}").json()["version"]["version"] == 2


def test_without_the_apps_guard_nothing_approves_or_builds(db, pid):
    n = ask(db, pid)

    # A request without the app's token never reaches the engine.
    with TestClient(build_app(TOKEN)) as bare:
        for path in (f"/v1/plans/{pid}/versions/{n}/approve", f"/v1/plans/{pid}/versions/{n}/build"):
            assert bare.post(path, json={}).status_code == 401
    # And the engine itself takes only the app's approval source, whoever calls it.
    for call in (plans.approve_version, plans.build):
        with pytest.raises(ServiceError) as refused:
            call(db, pid, n, approval=None)
        assert refused.value.code == "forbidden"
    assert db.latest_plan_version(pid)["state"] == "asking"
    assert plans.get(db, pid)["state"] == "open"
