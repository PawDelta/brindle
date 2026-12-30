"""A builder asks to revise the plan it is building, and only the person answers
(brindle.plan_revision_requests)."""

import pytest
from starlette.testclient import TestClient

from brindle import identity_lock, mcp_server, plan_docs, plan_revision_requests, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from brindle.service.errors import ServiceError
from test_plan_versions import PID, ROOT, building, clock, plan  # noqa: F401 - fixtures
from test_plans import AUTH, TOKEN, messages


def _plan_rows(db) -> list:
    """Everything a request must leave alone: the plan, its versions, its revisions and the builder's inbox."""
    return [[tuple(r) for r in db.conn.execute(f"SELECT * FROM {table}")]
            for table in ("plans", "plan_versions", "plan_revisions", "inbox")]


def test_a_builders_request_changes_nothing_until_the_person_accepts_it(db, plan, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BRINDLE_AGENT_ID", ROOT)
    building(db, clock)
    before = _plan_rows(db)

    def ask(reason):
        mcp_server.request_plan_revision(plan, 1, 1, reason)
        return client.get(path).json()

    def refused(**changed):
        got = client.post(path, json={**answer, **changed})
        return got.status_code, got.json()["error"]["code"]

    path = f"/v1/sessions/{ROOT}/plan-revision-request"
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.get(path).json() is None
        asked = ask("The API can't filter by org.")
        assert (asked["plan_id"], asked["version"], asked["rev"], asked["reason"]) == (
            PID, 1, 1, "The API can't filter by org.")
        answer = {"request": asked["id"], "version": 1, "rev": 1, "accept": True}

        # Nobody but the person, and only for the version and revision they were shown.
        with pytest.raises(ServiceError) as error:
            plan_revision_requests.resolve(db, ROOT, asked["id"], 1, 1, True, approval=None)
        assert error.value.code == "forbidden"
        assert refused(rev=2) == refused(version=2) == (409, "stale")
        assert _plan_rows(db) == before and client.get(path).json() == asked

        # Declined: the builder hears why, the build goes on, and the answer can't be changed.
        assert client.post(path, json={**answer, "accept": False, "note": "Filter in the app."}).json()["accepted"] is False
        assert _plan_rows(db)[:3] == before[:3] and plans.phase(db, plan) == plans.P_BUILDING
        assert "Filter in the app." in messages(db)[-1]
        assert refused() == (409, "stale") and client.get(path).json() is None

        # Accepted: one draft, one message, and the build waits for the next version.
        answer["request"] = ask("Filtering in the app is too slow.")["id"]
        told = len(messages(db))
        got = client.post(path, json={**answer, "note": "Add an org filter."}).json()
        assert got["accepted"] and got["draft_rev"] == plans.get(db, plan)["rev"] == 2
        assert plans.phase(db, plan) == plans.P_PAUSED and plans.holding(db, ROOT)["id"] == plan
        assert refused() == (409, "stale")
        [message] = messages(db)[told:]
        assert "Add an org filter." in message


@pytest.mark.parametrize("ended", [
    pytest.param(False, id="locked-session"),
    pytest.param(True, id="kept-plan", marks=pytest.mark.variant(
        "a plan kept from an ended session isn't covered by the session's lock")),
])
def test_another_account_neither_reads_nor_answers_a_request(db, plan, clock, monkeypatch, ended):  # noqa: F811
    building(db, clock)
    asked = plan_revision_requests.request(db, db.get_agent(ROOT), plan, 1, 1, "The API can't filter by org.")
    if ended:
        db.conn.execute("UPDATE plans SET owner='someone-else' WHERE id=?", (plan,))
        db.update_agent(ROOT, dismissed_at=clock.tick())
    else:
        monkeypatch.setattr(identity_lock, "locked_by", lambda root: "other@example.com" if root == ROOT else None)
    before = _plan_rows(db)

    path = f"/v1/sessions/{ROOT}/plan-revision-request"
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        read = client.get(path)
        answered = client.post(path, json={"request": asked["id"], "version": 1, "rev": 1, "accept": True})
    assert "Org presets" not in read.text and "filter by org" not in read.text
    assert answered.status_code == (404 if ended else 403) and _plan_rows(db) == before


@pytest.mark.parametrize("opening", [
    pytest.param(True, id="while-the-library-draft-opens", marks=pytest.mark.variant(
        "a decline during the Library call must not override the accepted request or send a second answer")),
    pytest.param(False, id="just-before", marks=pytest.mark.variant(
        "declined after the accept read the request as open: only a second look under the guard sees it")),
])
def test_a_declined_request_never_opens_the_librarys_draft(db, plan, clock, monkeypatch, opening):  # noqa: F811
    building(db, clock)
    asked = plan_revision_requests.request(db, db.get_agent(ROOT), plan, 1, 1, "The API can't filter by org.")
    declined, opened, told = [], [], len(messages(db))

    def answer(accept):
        return plan_revision_requests.resolve(db, ROOT, asked["id"], 1, 1, accept, approval=PERSON_IN_APP)

    def decline():
        if not declined:
            declined.append(None)       # once: declining takes the guard too
            try:
                declined[0] = answer(False)["accepted"] is False
            except ServiceError as e:
                declined[0] = e.code

    def library_draft(*a, **kw):
        opened.append(True)
        if opening:
            decline()

    guard = plan_docs.revision_guard

    def guarded(*a, **kw):
        if not opening:
            decline()
        return guard(*a, **kw)

    monkeypatch.setattr(plans, "_library_draft", library_draft)
    monkeypatch.setattr(plan_docs, "revision_guard", guarded)
    if opening:         # the accept has it: the decline is refused, and nothing is half done
        assert answer(True)["accepted"] and declined == ["plan_busy"]
        assert plans.phase(db, plan) == plans.P_PAUSED
    else:
        with pytest.raises(ServiceError) as error:
            answer(True)
        assert (error.value.code, declined, opened) == ("stale", [True], [])
        assert plans.phase(db, plan) == plans.P_BUILDING
    assert len(messages(db)) == told + 1        # the builder hears one answer, never both


@pytest.mark.parametrize("replaced", [
    pytest.param(False, id="same-draft", marks=pytest.mark.variant(
        "stopped between opening the draft and sending the feedback: the build stays paused and nobody is told")),
    pytest.param(True, id="newer-draft", marks=pytest.mark.variant(
        "the draft it opened was discarded and another started: finishing would send back a draft nobody accepted")),
])
def test_an_accept_cut_short_is_finished_once_and_never_on_a_newer_draft(db, plan, clock, monkeypatch, replaced):  # noqa: F811
    building(db, clock)
    asked = plan_revision_requests.request(db, db.get_agent(ROOT), plan, 1, 1, "The API can't filter by org.")
    told = len(messages(db))

    def stopped(*a, **kw):
        raise RuntimeError("the daemon stopped here")

    with monkeypatch.context() as cut:      # after the draft is opened, before the feedback is sent
        cut.setattr(plans, "decide", stopped)
        with pytest.raises(RuntimeError):
            plan_revision_requests.resolve(db, ROOT, asked["id"], 1, 1, True, "Add an org filter.",
                                           approval=PERSON_IN_APP)
    assert plans.phase(db, plan) == plans.P_PAUSED and len(messages(db)) == told
    assert plan_revision_requests.current(db, ROOT)["state"] == "accepting"
    if replaced:
        plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())
        plans.start_draft(db, plan, author="person", now=clock.tick())

    plan_revision_requests.recover(db)
    plan_revision_requests.recover(db)

    sent = messages(db)[told:]
    assert plan_revision_requests.current(db, ROOT) is None      # never left waiting
    assert plans.get(db, plan)["state"] == ("open" if replaced else "redirected")
    assert [m.count("Add an org filter.") for m in sent] == ([] if replaced else [1])
