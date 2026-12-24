import pytest

from brindle import plan_docs, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.pro import shared_docs
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plan_library_versions import DESIGN, asking, library, parts  # noqa: F401 - fixtures
from test_plan_version_routes import app, ask, pid, session  # noqa: F401 - fixtures


def test_withdraw_request_returns_the_same_text_to_draft(app, db, pid):
    version = ask(db, pid)
    before = plans.get(db, pid)

    response = app.post(f"/v1/plans/{pid}/versions/{version}/withdraw", json={})

    assert response.status_code == 200, response.text
    assert response.json()["plan"]["phase"] == "draft"
    assert db.plan_versions(pid) == []
    assert plans.get(db, pid)["markdown"] == before["markdown"]

    stale = app.post(f"/v1/plans/{pid}/decide", json={"rev": before["rev"], "approved": True, "picks": {}})
    assert stale.status_code == 409, stale.text
    assert db.plan_versions(pid) == []


def test_stale_actions_cannot_target_a_replacement_request(app, db, pid):
    version = ask(db, pid)
    path = f"/v1/plans/{pid}"
    plans.withdraw_ask(db, pid, version, by=plan_docs.SUPERVISOR)
    edited = app.post(f"{path}/edit", json={"rev": plans.get(db, pid)["rev"], "section": "lede",
                                          "before": "One page.", "after": "Presets per workspace."})
    assert edited.status_code == 200, edited.text
    replacement = ask(db, pid, edited.json()["rev"])

    approved = app.post(f"{path}/versions/{version}/approve", json={})
    withdrawn = app.post(f"{path}/versions/{version}/withdraw", json={})

    assert approved.status_code == 404, approved.text
    assert withdrawn.status_code == 404, withdrawn.text
    latest = db.latest_plan_version(pid)
    assert (latest["version"], latest["state"]) == (replacement, "asking")


@pytest.mark.variant("Approving straight from a draft must archive the older request, as asking does.")
def test_approving_a_draft_retires_the_older_request(app, db, pid):
    older = ask(db, pid)
    draft = plans.start_draft(db, pid, author=plan_docs.PERSON)

    plans.decide(db, pid, draft["draft_rev"], True, approval=PERSON_IN_APP)

    states = {v["version"]: v["state"] for v in db.plan_versions(pid)}
    assert states == {older: "archived", older + 1: "approved"}


def test_library_refusal_keeps_the_request(db, library, backend):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    pending = db.latest_plan_version(pid)
    backend.routes[f"POST {DESIGN}/reopen"] = lambda f, h: (409, {"error": "conflict"})

    with pytest.raises(ServiceError) as refused:
        plans.withdraw_ask(db, pid, pending["version"], by=plan_docs.SUPERVISOR)

    assert refused.value.code == "library_refused"
    assert db.latest_plan_version(pid) == pending
    assert plans.phase(db, pid) == "asking"
    assert lib.frozen == pending["library_rev"]


@pytest.mark.variant("Withdrawing a shared request must unfreeze the Library, drop its sign-offs and never reuse its version.")
def test_shared_withdrawal_reopens_the_version_and_clears_its_sign_offs(db, library):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    pending = db.latest_plan_version(pid)
    lib.sign_offs.append({"rev": pending["library_rev"], "sub": "u_a", "at": 9.0})
    shared_docs.sync(db, pid, **net)
    assert plans.gate(db, plans.get(db, pid))["signed"] == 1

    plans.withdraw_ask(db, pid, pending["version"], by=plan_docs.SUPERVISOR)

    assert lib.frozen is None
    assert lib.sign_offs == []
    shared_docs.sync(db, pid, **net)
    assert plans.is_quiet(db, pid) and db.plan_versions(pid) == []

    lib.freeze()
    shared_docs.sync(db, pid, **net)
    assert db.latest_plan_version(pid)["version"] > pending["version"]


@pytest.mark.parametrize("action,sent", [
    ("decide", {"approved": True, "picks": {}}),
    ("draft", {}),
])
def test_shared_plan_refuses_a_window_showing_a_withdrawn_version(app, db, library, action, sent):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [])
    shown = db.latest_plan_version(pid)
    rev = plans.get(db, pid)["rev"]
    plans.withdraw_ask(db, pid, shown["version"], by=plan_docs.SUPERVISOR)

    stale = app.post(f"/v1/plans/{pid}/{action}",
                     json={"rev": rev, "on_screen_version": shown["version"], **sent})

    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale"
    assert db.plan_versions(pid) == []


def test_send_back_refuses_a_request_withdrawn_while_it_was_being_saved(db, library, monkeypatch):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [])
    shown = db.latest_plan_version(pid)["version"]
    confirmed = plan_docs.confirmed

    def withdrawn_meanwhile(*args):
        plans.withdraw_ask(db, pid, shown, by=plan_docs.SUPERVISOR)
        return confirmed(*args)

    monkeypatch.setattr(plan_docs, "confirmed", withdrawn_meanwhile)     # read between decide's check and its write

    with pytest.raises(ServiceError) as refused:
        plans.decide(db, pid, plans.get(db, pid)["rev"], False, approval=PERSON_IN_APP, on_screen_version=shown)

    assert refused.value.code == "stale"
    assert plans.get(db, pid)["state"] == "open"


def test_withdrawing_an_outdated_request_does_not_reopen_the_newer_library_version(db, library):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [])
    pending = db.latest_plan_version(pid)
    lib.freeze()
    newer = lib.frozen

    with pytest.raises(ServiceError) as refused:
        plans.withdraw_ask(db, pid, pending["version"], by=plan_docs.SUPERVISOR)

    assert refused.value.code == "library_refused"
    assert lib.frozen == newer
    assert db.latest_plan_version(pid) == pending


def test_asking_for_a_new_version_archives_the_previous_request(db, pid):
    first = ask(db, pid)
    draft = plans.start_draft(db, pid, author=plan_docs.SUPERVISOR)
    assert db.latest_plan_version(pid)["state"] == "asking"

    second = ask(db, pid, draft["draft_rev"])

    assert [(v["version"], v["state"]) for v in db.plan_versions(pid)] == [
        (first, "archived"), (second, "asking"),
    ]
    with pytest.raises(ServiceError) as old:
        plans.withdraw_ask(db, pid, first, by=plan_docs.PERSON)
    assert old.value.code == "not_latest"

    plans.withdraw_ask(db, pid, second, by=plan_docs.PERSON)
    assert plans.phase(db, pid) == "draft"
    with pytest.raises(ServiceError) as discard:
        plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert discard.value.code == "no_version"
