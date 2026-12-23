import pytest

from brindle import plan_ownership
from brindle.db import Agent, Workspace
from brindle.pro import license, shared_docs
from test_plan_library_save import library, new_plan, session  # noqa: F401
from test_plan_retention_reader import reader


@pytest.mark.parametrize("shared", [
    pytest.param(False, marks=pytest.mark.variant(
        "A local draft must remain visible in Archived when the server listing is unavailable",
    )),
    pytest.param(True, marks=pytest.mark.variant(
        "The shared Library copy has a different document ID and must follow the local plan's archive state",
    )),
])
def test_archive_round_trip_in_library(db, session, library, monkeypatch, shared):  # noqa: F811
    monkeypatch.setattr(license, "current", lambda **kwargs: library.account)
    plan = new_plan(db, "v_00000000000a", "Presets per org.")
    doc = plan
    if shared:
        shared_docs.share(db, plan, {"kind": "group", "id": "t_1"})
        doc = shared_docs.link(db, plan)["doc_id"]

    with reader() as app:
        def listed(**query):
            response = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user", **query})
            assert response.status_code == 200
            return {d["doc_id"]: d for d in response.json()["docs"]}

        active = listed()
        assert set(active) == {doc}
        assert active[doc]["local_plan_id"] == plan
        assert listed(archived="1") == {}
        assert app.post(f"/v1/plans/{plan}/archive").status_code == 200
        assert listed() == {}
        archived = listed(archived="1")
        assert set(archived) == {doc}
        assert archived[doc]["local_plan_id"] == plan and archived[doc]["archived"]
        if shared:
            assert listed(scope="team:t_1") == {}
            with monkeypatch.context() as teammate:
                teammate.setattr(library.account, "sub", "teammate")
                assert set(listed(scope="team:t_1")) == {doc}
                assert app.post(f"/v1/plans/{plan}/unarchive").status_code == 404
        else:
            library.lookup_status = 503
            assert set(listed(archived="1", session=session)) == {plan}
            library.lookup_status = 200
        assert app.get(f"/v1/plans/{plan}").json()["state"] == "open"
        assert app.post(f"/v1/plans/{plan}/unarchive").status_code == 200
        assert set(listed()) == {doc}
        assert listed(archived="1") == {}

    if shared:
        assert library.docs[doc]["scopes"] == [{"kind": "group", "id": "t_1"}]


@pytest.mark.variant("A live replacement can take the shared document's row from an older archived import")
def test_archive_retained_import_when_same_document_is_built_again(db, library, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(license, "current", lambda **kwargs: library.account)
    repo = str(tmp_path)
    db.add_workspace(Workspace("ws", repo, "main", "main", "main", None, repo, None, "brindle-ws", 1))
    for window, root in enumerate(("older", "newer"), start=1):
        db.add_agent(Agent(root, "ws", "supervisor", "claude", None, "interactive", "idle", f"%{window}", None, 1, headless=1))
    doc_id = "shared-build"
    library.docs[doc_id] = {"source": {"kind": "goal", "ref": "remote-plan", "session": "author"}}
    view = {"rev": 3, "title": "Org presets", "markdown": "## Rollout\n\nStart with one team.",
            "decisions": [], "split": []}
    ownership = {"author": {"id": "author"}, "build": {"by": {"id": library.account.sub}}}
    older = plan_ownership.import_plan(db, doc_id, view, ownership, root_id="older")
    db.delete_agent("older")

    with reader() as app:
        assert app.post(f"/v1/plans/{older}/archive").status_code == 200
        newer = plan_ownership.import_plan(db, doc_id, view, ownership, root_id="newer")
        [active] = app.get("/v1/analysis-docs?drafts=true&scope=user").json()["docs"]
        assert active["doc_id"] == doc_id and active["local_plan_id"] == newer
        archived_url = "/v1/analysis-docs?archived=1&scope=user"
        [archived] = app.get(archived_url).json()["docs"]
        assert archived["doc_id"] == archived["local_plan_id"] == older
        assert archived["draft"]["session"] == "older"
        assert app.get("/v1/analysis-docs?archived=1&scope=team:t_1").json()["docs"] == [archived]
        assert app.post(f"/v1/plans/{archived['local_plan_id']}/unarchive").status_code == 200
        assert app.get(archived_url).json()["docs"] == []
