import pytest
from typer.testing import CliRunner

from brindle import cli, plan_ownership
from brindle.daemon import routes_actions, routes_read
from brindle.db import Agent, Workspace
from brindle.pro import analysis_docs, license, local_library, shared_docs
from test_plan_library_save import library, new_plan, session  # noqa: F401
from test_plan_retention_reader import reader


@pytest.fixture
def archiving(library, monkeypatch):  # noqa: F811
    """The Library with the server's per-person archive (pawdelta-web docs/doc-archive-api.md).
    ``archive_answer``: what archive and unarchive answer instead of doing it.
    ``delete``: "lost" deletes a doc but its reply never arrives, "offline" is that with the server out of
    reach from then on, "refused" doesn't delete it."""
    library.archive_answer = library.delete = None
    library.team_errors = {}

    def call(method, path, body=None, **kwargs):
        route = path.split("?")[0].split("/")[2:]
        if method == "GET" and route == ["scopes"]:
            teams = [{"kind": "group", "id": team} for team in library.team_errors]
            return 200, {"scopes": [*teams, {"kind": "user", "id": library.account.sub}]}
        if method == "GET" and route == []:
            for team, answer in library.team_errors.items():
                if f"scope_id={team}" in path:
                    return answer
            status, got = library(method, path, body, **kwargs)
            docs = [dict(d, archived_at=library.docs[d["doc_id"]].get("archived_at")) for d in got["docs"]]
            return status, {"docs": [d for d in docs if "archived=1" in path or d["archived_at"] is None]}
        if len(route) == 1 and route[0] not in library.docs:
            if library.delete == "offline":
                raise RuntimeError("offline")
            return 404, {"error": "not_found"}
        if method == "GET" and len(route) == 1:
            if library.docs[route[0]].get("read_error"):
                return library.docs[route[0]].get("read_status", 500), {"error": "internal_error"}
            return 200, {"source": library.docs[route[0]]["source"]}
        if method == "DELETE" and len(route) == 1:
            if library.delete == "refused":
                return 500, {"error": "boom"}
            del library.docs[route[0]]
            if library.delete in ("lost", "offline"):
                raise RuntimeError("connection reset")
            return 200, {}
        if route[1:] in (["archive"], ["unarchive"]):
            if library.archive_answer:
                return library.archive_answer
            library.docs[route[0]]["archived_at"] = 5 if route[1] == "archive" else None
            return 200, {"id": route[0]}
        return library(method, path, body, **kwargs)

    monkeypatch.setattr(analysis_docs, "_call", call)
    monkeypatch.setattr(license, "current", lambda **kwargs: library.account)
    return library


def listed(app, **query):
    response = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user", **query})
    assert response.status_code == 200
    return {d["doc_id"]: d for d in response.json()["docs"]}


def test_library_doc_without_a_local_plan_archives_and_comes_back(db, archiving):
    # Rendering the full plan can fail even when the server can archive it.
    archiving.docs["theirs"] = {"source": None, "read_error": True}
    with reader() as app:
        assert app.post("/v1/analysis-docs/theirs/archive").status_code == 200
        assert listed(app) == {}
        assert set(listed(app, archived="1")) == {"theirs"}
        assert app.post("/v1/analysis-docs/theirs/unarchive").status_code == 200
        assert set(listed(app)) == {"theirs"} and listed(app, archived="1") == {}

    def run(*args):
        result = CliRunner().invoke(cli.app, ["docs", *args])
        assert result.exit_code == 0, result.output
        return result.output

    run("archive", "theirs")
    assert "theirs" not in run("list") and "theirs" in run("list", "--archived")
    run("unarchive", "theirs")
    assert "theirs" in run("list") and "theirs" not in run("list", "--archived")


def test_restore_personal_doc_with_unrelated_team_down(db, session, archiving):  # noqa: F811
    other = new_plan(db, "v_00000000000a", "Presets per org.")
    archiving.docs["mine"] = {"source": None, "archived_at": 5}
    archiving.team_errors["t_1"] = 500, {"error": "internal_error"}
    with reader() as app:
        assert app.post(f"/v1/plans/{other}/archive").is_success
        assert app.post("/v1/analysis-docs/mine/unarchive").is_success
        assert set(listed(app)) == {"mine"} and set(listed(app, archived="1")) == {other}


@pytest.mark.parametrize("gone", [pytest.param(403, marks=pytest.mark.variant("a team that denies its listing must not block the restore")), pytest.param(404, marks=pytest.mark.variant(
    "a team that disappeared since the scopes were cached must not block the restore"))])
def test_restore_saved_copy_linked_only_by_source(db, session, archiving, gone):  # noqa: F811
    plan = new_plan(db, "v_00000000000a", "Presets per org.")
    archiving.team_errors["t_1"] = 500, {"error": "internal_error"}
    archiving.team_errors["t_2"] = gone, {"error": "refused"}
    archiving.docs["saved"] = {"source": {"kind": "goal", "ref": plan, "session": session},
                               "read_error": True, "archived_at": 5}
    with reader() as app:
        assert app.post(f"/v1/plans/{plan}/archive").is_success
        assert app.post("/v1/analysis-docs/saved/unarchive").is_success
        assert set(listed(app)) == {"saved"} and listed(app, archived="1") == {}
        # A server from before the archive routes: the plan already found is restored, not read again.
        assert app.post(f"/v1/plans/{plan}/archive").is_success
        archiving.archive_answer = 404, {"detail": "Not Found"}
        assert app.post("/v1/analysis-docs/saved/unarchive").is_success
        archiving.archive_answer = None
        # Rate limited: fail now rather than spend more of the same quota on every team's listing.
        archiving.docs["saved"]["read_status"] = 429
        assert app.post(f"/v1/plans/{plan}/archive").is_success
        assert not app.post("/v1/analysis-docs/saved/unarchive").is_success


@pytest.mark.variant("An archived shared plan must not look missing from the Library and return as a local draft")
def test_archived_shared_library_doc_is_no_draft_and_unarchive_clears_both(db, session, archiving):  # noqa: F811
    plan = new_plan(db, "v_00000000000a", "Presets per org.")
    shared_docs.share(db, plan, {"kind": "group", "id": "t_1"})
    doc = shared_docs.link(db, plan)["doc_id"]
    archiving.docs[doc]["archived_at"] = 5      # archived from another Mac: only the server knows
    with reader() as app:
        assert listed(app) == {}
        assert listed(app, archived="1")[doc]["local_plan_id"] == plan
        # An earlier create of the plan is still found, archived, so a share never makes a second one.
        assert shared_docs._find("me", {"id": plan, "root_id": session}, None, None, design=False) == doc
        assert app.post(f"/v1/plans/{plan}/archive").status_code == 200
        archiving.docs[doc]["read_error"] = True
        assert app.post(f"/v1/analysis-docs/{doc}/unarchive").status_code == 200
        assert set(listed(app)) == {doc} and listed(app, archived="1") == {}


@pytest.mark.variant("A doc moved here shares its server copy's id and one shared from here doesn't: either must follow it")
def test_library_doc_kept_on_this_mac_follows_its_server_copy(db, archiving):
    # A doc moved here keeps the server's id; one shared from here has an id of its own.
    for kept_id, server_id in (("moved", "moved"), ("local-1", "uploaded")):
        archiving.docs[server_id] = {"source": None}
        local_library.add([{"name": "a.md", "md": "# A"}], None, doc_id=kept_id)
        local_library.update(kept_id, server_id=server_id)
    with reader() as app:
        assert app.post("/v1/analysis-docs/moved/archive").status_code == 200
        assert app.post("/v1/analysis-docs/uploaded/archive").status_code == 200     # the team view's id
        assert listed(app) == {} == listed(app, scope="team:t_1")
        assert set(listed(app, archived="1")) == {"moved", "local-1"}
        assert app.post("/v1/analysis-docs/moved/unarchive").status_code == 200
        local_library.update("local-1", archived_at=5)      # not handed over yet: the team view's id clears it too
        assert app.post("/v1/analysis-docs/uploaded/unarchive").status_code == 200
        assert set(listed(app)) == {"moved", "local-1"} and listed(app, archived="1") == {}

    archiving.archive_answer = (404, {"detail": "Not Found"})       # an older server: this Mac's record holds it
    run = CliRunner().invoke
    assert run(cli.app, ["docs", "archive", "local-1"]).exit_code == 0
    assert "uploaded" not in run(cli.app, ["docs", "list"]).output
    assert "uploaded" in run(cli.app, ["docs", "list", "--archived"]).output
    with reader() as app:
        assert "uploaded" not in listed(app, scope="team:t_1")
        assert "uploaded" in listed(app, scope="team:t_1", archived="1")


def test_library_doc_keeps_its_archive_when_shared_and_unshared(db, archiving, monkeypatch):
    kept = local_library.add([{"name": "a.md", "md": "# A"}], None, doc_id="local-1", identity="a" * 40)["doc_id"]
    monkeypatch.setattr(local_library, "_upload",
                        lambda *a: archiving.docs.setdefault("uploaded", {"source": None, "scopes": []}) and "uploaded")
    monkeypatch.setattr(routes_actions, "library_on_this_mac", lambda repo=None: True)
    team = {"scope": "team:t_1"}
    with reader() as app:
        assert app.post(f"/v1/analysis-docs/{kept}/archive").status_code == 200
        archiving.archive_answer = (500, {"error": "boom"})     # the share stands, and the next one hands it over
        assert app.post(f"/v1/analysis-docs/{kept}/share", json=team).status_code == 200
        archiving.archive_answer = None
        assert app.post(f"/v1/analysis-docs/{kept}/share", json=team).status_code == 200
        assert listed(app) == {} == listed(app, **team)
        archiving.docs["uploaded"]["archived_at"] = None        # unarchived on the website
        routes_read.forget_listings()
        assert set(listed(app)) == {kept}
        assert app.post("/v1/analysis-docs/uploaded/archive").status_code == 200     # the team view's id
        assert app.request("DELETE", f"/v1/analysis-docs/{kept}/share", json=team).status_code == 200
        assert local_library.get(kept)["server_id"] is None
        assert listed(app) == {} and set(listed(app, archived="1")) == {kept}


@pytest.mark.parametrize("delete, held_here", [
    pytest.param("lost", 5, marks=pytest.mark.variant("The copy is gone all the same: it counts as deleted")),
    pytest.param("offline", 5, marks=pytest.mark.variant(
        "Nothing can be checked after the delete, so this Mac must already hold the archive")),
    pytest.param("refused", None, marks=pytest.mark.variant(
        "The copy stands and holds the archive: a second one here would outlast an unarchive on the website")),
])
@pytest.mark.parametrize("leaves", ["unshare", "move"])
def test_library_doc_keeps_its_archive_when_deleting_its_server_copy_fails(db, archiving, monkeypatch, leaves, delete,
                                                                           held_here):
    archiving.docs["uploaded"] = {"source": None, "scopes": [], "archived_at": 5}
    local_library.add([{"name": "a.md", "md": "# A"}], None, doc_id="local-1")
    local_library.update("local-1", server_id="uploaded", shared=[{"kind": "group", "id": "t_1"}])
    monkeypatch.setattr(routes_actions, "library_on_this_mac", lambda repo=None: True)
    archiving.delete = delete
    if leaves == "move":
        assert local_library._to_local("user_1", None, None) == ((1, 0) if delete == "lost" else (0, 1))
    else:
        with reader() as app:
            got = app.request("DELETE", "/v1/analysis-docs/local-1/share", json={"scope": "team:t_1"})
            assert got.is_success == (delete == "lost")
    record = local_library.get("local-1")
    assert record.get("archived_at") == held_here
    assert record["server_id"] == (None if delete == "lost" else "uploaded")
    archiving.delete = None
    shown = "uploaded" if delete == "refused" else "local-1"
    assert shown in CliRunner().invoke(cli.app, ["docs", "list", "--archived"]).output


def test_library_doc_kept_only_on_this_mac_archives_and_comes_back(db, archiving):
    local_library.add([{"name": "a.md", "md": "# A"}], None, doc_id="local-1", meta={"topics": ["auth"]})
    with reader() as app:
        def topics():
            return app.get("/v1/analysis-docs/topics", params={"scope": "user"}).json()["topics"]

        assert "archived_at" in listed(app)["local-1"] and topics()
        assert app.post("/v1/analysis-docs/local-1/archive").status_code == 200
        assert listed(app) == {} and set(listed(app, archived="1")) == {"local-1"} and topics() == []
        assert "local-1" in CliRunner().invoke(cli.app, ["docs", "list", "--archived"]).output
        assert app.post("/v1/analysis-docs/local-1/unarchive").status_code == 200
        assert set(listed(app)) == {"local-1"} and listed(app, archived="1") == {}


@pytest.mark.parametrize("answer, falls_back", [
    pytest.param((503, {"error": "service_unavailable"}), True, id="no-archive-table", marks=pytest.mark.variant(
        "A server without the archive table answers 503, which must not be read as an outage")),
    pytest.param((404, {"detail": "Not Found"}), True, id="older-server", marks=pytest.mark.variant(
        "A server from before the archive routes answers 404, not 503, for a doc it can read")),
    pytest.param((403, {"error": "entitlement_required"}), False, id="refused", marks=pytest.mark.variant(
        "A permission refusal must not be taken for a server that can't archive")),
])
def test_library_doc_archive_the_server_will_not_take(db, session, archiving, answer, falls_back):  # noqa: F811
    plan = new_plan(db, "v_00000000000a", "Presets per org.")
    shared_docs.share(db, plan, {"kind": "group", "id": "t_1"})
    doc = shared_docs.link(db, plan)["doc_id"]
    archiving.docs["theirs"] = {"source": None}
    archiving.archive_answer = answer
    with reader() as app:
        assert app.post("/v1/analysis-docs/theirs/archive").status_code >= 400
        assert app.post(f"/v1/analysis-docs/{doc}/archive").is_success == falls_back
        assert set(listed(app, archived="1")) == ({doc} if falls_back else set())
        assert "theirs" in listed(app)
        assert app.post(f"/v1/analysis-docs/{doc}/unarchive").is_success == falls_back
        assert set(listed(app)) == {doc, "theirs"}
        assert not app.post("/v1/analysis-docs/theirs/unarchive").is_success      # no local plan to restore instead
        if falls_back:      # deleted or revoked since: the local link alone must not report a restore
            assert app.post(f"/v1/analysis-docs/{doc}/archive").is_success
            del archiving.docs[doc]
            assert not app.post(f"/v1/analysis-docs/{doc}/unarchive").is_success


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
