"""Recipient Inbox rows and the Library access-request contract."""

import pytest

from brindle import inbox_team
from brindle.pro import analysis_docs, auth, credentials, review_queue
from test_shared_reader import app, lib  # noqa: F401
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401
from test_shared_plan_docs import DESIGN, DOC, TEAM_LOGIN, _signed_in, sent


@pytest.mark.variant("a plain viewer, not only a reviewer, must get Shared with you")
def test_viewer_receives_shared_item(db, monkeypatch):
    class Feed:
        def call(self, *args, **kwargs):
            return 200, {"items": [{"kind": "shared_with_you", "item_key": "shared:ad_1",
                                    "doc_id": "ad_1", "title": "Plan", "sender": {"sub": "author"}}]}

    monkeypatch.setattr(review_queue, "account", lambda *a: (Feed(), "viewer", "token"))
    inbox_team.clear()
    try:
        inbox_team.poll(db)
        rows = inbox_team.items("viewer")
        assert len(rows) == 1
        assert rows[0].doc == "ad_1" and rows[0].inbox_group == "from_team"
        assert rows[0].from_person.sub == "author"
        assert inbox_team.items("other") == []
    finally:
        inbox_team.clear()


@pytest.mark.variant("A reader without document access can still request it through the legacy unscoped route")
def test_asking_for_a_design_you_may_not_read_succeeds(db, lib, app):
    """UC-36: the Library tells someone who may not read the design only that they asked."""
    asked = {"role": "comment", "status": "pending"}
    lib.calls.routes[f"POST {DESIGN}/access-requests"] = lambda f, h: (200, {"doc_id": DOC, "access_request": asked})
    response = app.post(f"/v1/shared-designs/{DOC}/access-requests", json={"role": "comment"})
    assert (response.status_code, response.json()["access_request"]) == (200, asked)


def test_chat_ask_stops_on_same_org_switch_before_dispatch(db, lib, app, monkeypatch):
    _, store = analysis_docs._session()
    monkeypatch.setattr(credentials, "default_store", lambda: store)
    dispatch = auth.authed
    key = f"POST {DESIGN}/access-requests"
    lib.calls.routes[key] = lambda f, h: (200, {"access_request": {"role": "comment"}})

    def switch_then_dispatch(*args, **kwargs):
        _signed_in(lib.calls, store, sub="user_2", features=list(TEAM_LOGIN))
        credentials.forget_request_records()
        return dispatch(*args, **kwargs)

    def ask(sub="user_1"):
        return app.post(f"/v1/shared-designs/{DOC}/access-requests", json={"role": "comment"},
                        params={"expected_org": "org_1", "expected_sub": sub})

    with monkeypatch.context() as change:
        change.setattr(auth, "authed", switch_then_dispatch)
        response = ask()
    assert sent(lib.calls, key) == []
    assert response.status_code == 402
    # A subsequent click on the same card must also refuse the already changed sign-in.
    assert ask().status_code == 409
    assert sent(lib.calls, key) == []
    assert ask("user_2").json()["me"] == "user_2"
    assert sent(lib.calls, key) == [{"role": "comment"}]


@pytest.mark.parametrize("action", ["grant", "decline"])
@pytest.mark.variant("grant and decline must each resolve the author's request")
def test_access_request_reaches_author(db, lib, app, monkeypatch, action):
    queued = []

    def request(form, headers):
        queued.append({"kind": "access_requested", "item_key": f"access:{DOC}:user_1",
                       "doc_id": DOC, "title": "Plan", "role": form["role"],
                       "requester": {"sub": "user_1", "name": "Reader"}})
        return 200, lib.view()

    lib.calls.routes[f"POST {DESIGN}/access-requests"] = request
    response = app.post(f"/v1/shared-designs/{DOC}/access-requests", json={"role": "edit"})
    assert response.status_code == 200

    def resolve(form, headers):
        queued.clear()
        lib.permissions["user_1"] = {"can_edit": action == "grant"}
        return 200, lib.view()

    _, store = analysis_docs._session()
    monkeypatch.setattr(credentials, "default_store", lambda: store)
    _signed_in(lib.calls, store, sub=lib.author, features=list(TEAM_LOGIN))
    lib.calls.routes[f"GET {inbox_team.FEED}"] = lambda f, h: (200, {"items": list(queued)})
    inbox_team.clear()
    try:
        inbox_team.poll(db)
        [row] = [item for item in app.get("/v1/inbox").json() if item["kind"] == inbox_team.ACCESS]
        assert row["from_person"]["sub"] == "user_1" and row["access_role"] == "edit"
        assert row["inbox_group"] == "needs_you"
        lib.calls.routes[f"POST {DESIGN}/access-requests/user_1/{action}"] = resolve
        resolved = app.post(f"/v1/shared-designs/{DOC}/access-requests/user_1/{action}", json={"role": row["access_role"]})
        assert resolved.status_code == 200
        assert row["item_key"] not in {item["item_key"] for item in app.get("/v1/inbox").json()}

        _signed_in(lib.calls, store, sub="user_1", features=list(TEAM_LOGIN))
        assert app.get(f"/v1/shared-designs/{DOC}").json()["can_edit"] is (action == "grant")
    finally:
        inbox_team.clear()
