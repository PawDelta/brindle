"""The Library can open written plans even after the session is gone."""

import pytest
from starlette.testclient import TestClient

from brindle.daemon.app import build_app
from brindle.pro import license, shared_docs
from brindle.service import sessions
from test_plan_library_save import library  # noqa: F401
from test_plan_session_closed import proposed  # noqa: F401


def reader():
    token = "t" * 43
    return TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def owned_plan(db, proposed, library, monkeypatch):  # noqa: F811
    db.conn.execute("UPDATE plans SET owner=? WHERE id=?", (library.account.sub, proposed))
    monkeypatch.setattr(license, "current", lambda **kwargs: library.account)
    return proposed


@pytest.mark.variant("A closed draft can be missing from the Library SQL results even when its rows survive cleanup")
def test_closed_plan_survives_cleanup_in_library(db, owned_plan):
    proposed = owned_plan
    app = reader()
    expected = app.get(f"/v1/plans/{proposed}").json()["markdown"]
    sessions.close_session(db, "boss")

    def assert_readable():
        docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
        assert [d["doc_id"] for d in docs] == [proposed]
        root = docs[0]["draft"]["session"]
        items = app.get(f"/v1/sessions/{root}/visuals").json()
        assert [v["id"] for v in items] == [proposed]
        plan = app.get(f"/v1/plans/{proposed}").json()
        assert plan["state"] == "closed" and plan["markdown"] == expected

    assert_readable()
    db.delete_workspace("ws")
    assert_readable()


@pytest.mark.variant("Deleting only the agent can leave an open draft eligible for upload without its supervisor")
def test_agent_removal_leaves_a_readable_local_plan(db, owned_plan, library):  # noqa: F811
    db.delete_agent("boss")
    app = reader()
    got = app.get("/v1/sessions/boss/visuals")
    assert got.status_code == 200 and [v["id"] for v in got.json()] == [owned_plan]
    assert not shared_docs.save_owed(db) and not library.docs


@pytest.mark.variant("An approved plan awaiting its first upload can leak to a different account after cleanup")
def test_unsaved_approved_history_stays_local_after_workspace_removal(db, owned_plan, library):  # noqa: F811
    proposed = owned_plan
    db.conn.execute("UPDATE plans SET state='approved' WHERE id=?", (proposed,))
    db.delete_workspace("ws")
    library.account.sub = "other"
    assert not shared_docs.save_owed(db) and not library.docs
    assert shared_docs.save_private(db, proposed) is None and not library.docs
    assert reader().get(f"/v1/plans/{proposed}").status_code == 404


def test_approved_plan_falls_back_to_local_history_only_while_library_is_unavailable(db, owned_plan, library):  # noqa: F811
    proposed = owned_plan
    with db.tx() as c:
        c.execute("UPDATE plans SET state='approved' WHERE id=?", (proposed,))
    saved = shared_docs.save_private(db, proposed)
    db.delete_agent("boss")
    app = reader()

    def listed():
        docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
        return [d["doc_id"] for d in docs]

    assert listed() == [saved]
    library.lookup_status = 503
    assert listed() == [proposed]
