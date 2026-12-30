"""Call counts for the plan sharing paths."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Event

import pytest
from starlette.testclient import TestClient

from brindle import plan_docs, plans, spawn, visual_offers
from brindle.daemon import routes_actions, routes_chat
from brindle.daemon.app import build_app
from brindle.db import DB
from brindle.pro import auth, credentials, shared_docs, shared_reader
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import AUTH, TOKEN, session  # noqa: F401 - fixture
from test_shared_plan_docs import BASE, DESIGN, DOC, TEAM, parts  # noqa: F401 - fixture
from plan_drafts import waiting_draft


@pytest.mark.variant("server calls for sharing a plan with the channel and Library open")
def test_share_with_channel_and_library_open(parts, backend, db, monkeypatch):
    from test_chat_library import CONV, LibraryApi
    from test_routes_chat import ME, signed_in
    from brindle.pro import chat_link

    pid, library, net = parts
    monkeypatch.setattr(credentials, "request_store", lambda pin=False: net["store"])
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: backend)
    message = {"t": "message", "seq": 1, "id": f"{CONV}:1", "at": 1, "by": ME,
               "library": {"doc": DOC, "title": library.title, "kind": "plan"}}
    link = signed_in(monkeypatch, LibraryApi(convs={CONV: [message]}))
    api = chat_link.ChatApi(link.org, session=lambda: (net["client"], net["store"]), device=lambda: "device")
    link.api = api
    remote = f"/orgs/{link.org}/chat"
    backend.routes.update({
        f"GET {remote}/people?q=&conv={CONV}": lambda f, h: (200, {"people": []}),
        f"GET {remote}/conversations/{CONV}/members": lambda f, h: (200, {"members": []}),
        f"GET {remote}/library/{DOC}/links": lambda f, h: (200, {"links": [{"conv": CONV, "seq": 1}]}),
        f"POST {remote}/conversations/{CONV}/messages": lambda f, h: (200, {"seq": 1}),
        f"GET {remote}/conversations/{CONV}/events?after=0&limit=100": lambda f, h: (200, {"events": [message]}),
    })
    scopes = [{"kind": "user", "id": "user_1"}, TEAM, {"kind": "org", "id": link.org}]
    backend.routes["GET /analysis-docs/scopes"] = lambda f, h: (200, {"scopes": scopes})
    for scope in scopes:
        path = f"/analysis-docs?scope_kind={scope['kind']}&scope_id={scope['id']}"
        backend.routes[f"GET {path}"] = lambda f, h: (200, {"docs": [{"doc_id": DOC}]})

    params = {"conv": CONV}
    routes_actions.docs_scopes()
    routes_chat.chat_people(db, params, {})
    routes_chat.chat_members(db, params, {})
    visible_scopes = [scopes[0], TEAM]
    backend.routes[f"GET {BASE}"] = lambda f, h: (200, {"doc_id": DOC, "title": library.title,
                                                        "design": library.view(), "scope": scopes[0],
                                                        "scopes": visible_scopes})
    backend.calls.clear()
    shared_docs.share(db, pid, TEAM, **net)
    api.send(CONV, {"library": message["library"]})
    link._apply(db, CONV, link._epoch_of(CONV), api.events(CONV, 0))
    assert routes_actions.docs_everywhere("/analysis-docs", None, {})[0][1]["docs"]
    assert routes_actions.docs_api("GET", BASE)["design"]
    card, = routes_chat.chat_library_links(db, {"doc": DOC}, {})["links"]
    for _ in range(2):
        routes_chat.chat_people(db, params, {})
        routes_chat.chat_members(db, params, {})
    assert len(backend.calls) <= 10, backend.paths()
    assert card["access"] and card["stage"] == "in-review"
    visible_scopes.remove(TEAM)
    assert routes_chat.chat_library_links(db, {"doc": DOC}, {})["links"][0]["stage"] == "drafting"
    library.sign_offs.append({"sub": "reviewer", "rev": library.rev})
    assert routes_chat.chat_library_links(db, {"doc": DOC}, {})["links"][0]["stage"] == "approved"
    added = {"sub": "u_new", "name": "New member"}
    backend.routes[f"GET {remote}/conversations/{CONV}/members"] = lambda f, h: (200, {"members": [added]})
    link._apply(db, CONV, link._epoch_of(CONV), {"head": 2, "events": [
        {"t": "member", "seq": 2, "change": "added", "sub": added["sub"]}]})
    assert routes_chat.chat_members(db, params, {})["members"][0]["sub"] == added["sub"]


@pytest.mark.variant("the Share panel's complete daemon traffic includes the first sync and both Library views")
def test_mounted_library_share_budget(parts, backend, monkeypatch, db):
    pid, library, net = parts
    monkeypatch.setattr(credentials, "request_store", lambda pin=False: net["store"])
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: backend)
    scopes = [{"kind": "user", "id": "user_1"}, TEAM, {"kind": "org", "id": "org_1"}]
    backend.routes["GET /analysis-docs/scopes"] = lambda f, h: (200, {"scopes": scopes})
    for scope in scopes:
        query = f"scope_kind={scope['kind']}&scope_id={scope['id']}"
        listed = [{"doc_id": "saved", "kind": "design"}] if scope == scopes[0] else []
        if scope in scopes[:2]:
            listed.append({"doc_id": DOC, "kind": "design"})
        backend.routes[f"GET /analysis-docs?{query}"] = lambda f, h, listed=listed: (200, {"docs": listed})
        backend.routes[f"GET /analysis-folders?{query}"] = lambda f, h: (200, {"folders": []})
    backend.routes["GET /analysis-docs/saved"] = lambda f, h: (200, {"doc_id": "saved"})
    backend.routes[f"GET {BASE}"] = lambda f, h: (200, {"doc_id": DOC, "title": library.title, "design": library.view(),
                                                        "scope": scopes[0], "scopes": scopes[:2]})
    for doc in ("saved", DOC):
        backend.routes[f"GET /orgs/org_1/analysis-docs/{doc}/work-items"] = lambda f, h: (200, {"items": []})
    backend.routes["GET /orgs/org_1/members"] = lambda f, h: (200, {"members": []})
    traffic = Path(__file__).parents[1] / "app/src/screens/Knowledge/shareRequests.test.json"
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        # The Library was already open on the saved card before the person pressed Share. It had read the
        # member list to name people, which the daemon keeps for a minute (OrgMembersCache).
        for path in ("/v1/analysis-docs/scopes", "/v1/library/work-items?ids=saved", "/v1/library/people"):
            assert app.get(path).is_success
        backend.calls.clear()
        start = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
        for request in json.loads(traffic.read_text()):
            method, path, *body = request.replace("v_checkout", pid).replace("filed", DOC).split(" ", 2)
            response = app.request(method, path, json=json.loads(body[0]) if body else None)
            assert response.is_success, (path, response.text)
            if path.endswith("/share"):
                assert response.json()["access"]["shared"]
        changes = db.conn.execute(
            "SELECT kind, json_extract(payload,'$.doc_id') FROM events WHERE id>?"
            " AND kind IN ('library.plan_filed','visual.plan_changed') AND json_extract(payload,'$.library_refresh_deferred') IS NULL"
            " ORDER BY id", (start,))
        assert [tuple(row) for row in changes] == [("library.plan_filed", DOC)]
        assert library.rev and len(backend.calls) <= 10, "\n".join(backend.paths())
        _add_teammate_comment(library)
        assert app.post(f"/v1/plans/{pid}/sync", json={}).is_success
        assert db.conn.execute("SELECT COUNT(*) FROM events WHERE id>? AND kind='visual.plan_changed'"
                               " AND json_extract(payload, '$.doc_id')=? AND json_extract(payload,'$.library_refresh_deferred') IS NULL",
                               (start, DOC)).fetchone()[0] == 1


def test_share_still_files_the_plan_when_its_access_sync_is_unavailable(parts, backend, monkeypatch, db):
    pid, _, net = parts
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: backend)
    backend.routes[f"GET {DESIGN}"] = lambda f, h: (503, {"error": "unavailable"})
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        response = app.post(f"/v1/plans/{pid}/share", json={"scope": TEAM, "include_access": True})
    assert response.is_success and response.json()["shared"] and response.json()["access"] is None
    assert db.conn.execute("SELECT 1 FROM events WHERE kind='library.plan_filed' AND json_extract(payload,'$.doc_id')=?",
                           (DOC,)).fetchone()


@pytest.mark.variant("a blocked outbound send separates the pull and delivery notifications beyond one Library refresh")
def test_first_share_pulls_and_sends_before_invalidating_the_library(parts, backend, monkeypatch, db):
    pid, library, net = parts
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: backend)
    _add_teammate_comment(library)
    sending, release = Event(), Event()

    def share_scope(form, headers):
        nonlocal start
        # A local comment after the plan has a Library document is eligible for delivery.
        writer = DB()
        try:
            plan_docs.comment(writer, pid, 1, {"kind": "section", "section": "summary"}, "Keep the host dedicated.")
            start = writer.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
        finally:
            writer.conn.close()
        return library.share(form, headers)

    def send_comment(form, headers):
        sending.set()
        release.wait()
        return library.comment(form, headers)

    backend.routes[f"POST {DESIGN}/comments"] = send_comment
    backend.routes[f"POST {BASE}/share"] = share_scope
    start = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]

    def invalidations():
        return [r[0] for r in db.conn.execute(
            "SELECT kind FROM events WHERE id>? AND json_extract(payload,'$.doc_id')=?"
            " AND kind IN ('visual.plan_changed','library.plan_filed')"
            " AND json_extract(payload,'$.library_refresh_deferred') IS NULL", (start, DOC))]

    with TestClient(build_app(TOKEN), headers=AUTH) as app, ThreadPoolExecutor(max_workers=1) as pool:
        share = pool.submit(app.post, f"/v1/plans/{pid}/share", json={"scope": TEAM, "include_access": True})
        share.add_done_callback(lambda _: sending.set())
        try:
            sending.wait()
            assert not share.done(), (share.result().text, backend.paths())
            assert any(t["author"].endswith("u_e") for t in plan_docs.fields(db, plans.get(db, pid))["threads"])
            assert invalidations() == []
        finally:
            release.set()
        assert share.result().is_success
    assert len(library.threads) == 2
    assert invalidations() == ["library.plan_filed"]


@pytest.mark.variant("call-count budget: the speed audit's one-draft-lookup fix stays fixed")
def test_plan_dto_looks_up_the_draft_once_when_no_replica_exists(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    plan = plans.propose(db, boss, "# Cloud workers", [], plan_id=waiting_draft(db))
    statements = []
    db.conn.set_trace_callback(statements.append)
    try:
        dto = plans.to_dto(db, plans.get(db, plan["id"]))
    finally:
        db.conn.set_trace_callback(None)

    assert dto["id"] == plan["id"]
    assert sum("FROM plan_shares WHERE plan_id=" in sql and "doc_id IS NOT NULL" in sql
               for sql in statements) == 1


@pytest.fixture
def shared(parts, backend, db, monkeypatch):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: backend)
    backend.calls.clear()
    return pid, library, net


def _library_wave(backend, *paths):
    """One 150 ms wave of Library latency if every call starts before any can finish."""
    together = Barrier(len(paths))
    spans = {}

    def track(path, serve):
        def reply(form, headers):
            try:
                together.wait(5)   # a loaded Windows runner can take over half a second to start a thread
            except BrokenBarrierError:
                # The guard also lets the original sequential implementation finish.
                spans[path] = len(spans) * 150
            else:
                spans[path] = 0
            return serve(form, headers)
        return reply

    for path in paths:
        backend.routes[path] = track(path, backend.routes[path])
    return spans


@pytest.mark.variant("perf: catches access reads going sequential again")
def test_access_overlaps_all_three_library_reads(shared, backend):
    pid, _, _ = shared
    paths = [f"GET {BASE}", f"GET {DESIGN}", f"GET {DESIGN}/people"]
    deadlines = []
    request = backend.request

    def handled(*args):
        deadlines.append(spawn.current())
        return request(*args)

    backend.request = handled
    spans = _library_wave(backend, *paths)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        response = app.get(f"/v1/plans/{pid}/access")
    assert response.status_code == 200, response.text
    assert sorted(backend.paths()) == sorted(paths)
    assert max(spans.values()) + 150 == 150  # simulated wall time
    assert deadlines[0] is not None and all(deadline is deadlines[0] for deadline in deadlines)


def _add_teammate_comment(library, thread=1, author="u_e"):
    library.threads.append({"id": thread, "kind": "comment", "rev": 1, "author": author,
                            "text": "Which VM?", "at": 5.0, "status": "open", "replies": [],
                            "anchor": {"kind": "section", "section": "summary"}})


def _show_teammate_name(backend):
    backend.routes[f"GET {DESIGN}/people"] = lambda f, h: (
        200, {"people": [{"id": "u_e", "display_name": "Dana"}]})


@pytest.mark.variant("perf: catches an idle sync re-reading the people directory")
def test_idle_sync_skips_the_directory(shared, backend, db):
    pid, library, net = shared
    _add_teammate_comment(library)
    _show_teammate_name(backend)
    assert shared_docs.sync(db, pid, **net)["pulled"]
    assert f"GET {DESIGN}/people" in backend.paths()
    assert plan_docs.fields(db, plans.get(db, pid))["threads"][0]["author_name"] == "Dana"
    backend.calls.clear()
    assert shared_docs.sync(db, pid, **net)["pulled"] == 0
    assert backend.paths() == [f"GET {DESIGN}"]


@pytest.mark.variant("perf: catches the idle-sync skip never re-reading names after an outage")
def test_idle_sync_recovers_names_after_a_directory_outage(shared, backend, db):
    pid, library, net = shared
    _add_teammate_comment(library)
    backend.routes[f"GET {DESIGN}/people"] = lambda f, h: (503, {"error": "unavailable"})
    assert shared_docs.sync(db, pid, **net)["pulled"]
    assert len(plan_docs.fields(db, plans.get(db, pid))["threads"]) == 1

    _show_teammate_name(backend)
    backend.calls.clear()
    assert shared_docs.sync(db, pid, **net)["pulled"]
    assert backend.paths() == [f"GET {DESIGN}", f"GET {DESIGN}/people"]
    assert plan_docs.fields(db, plans.get(db, pid))["threads"][0]["author_name"] == "Dana"
    backend.calls.clear()
    shared_docs.sync(db, pid, **net)
    assert backend.paths() == [f"GET {DESIGN}"]


@pytest.mark.variant("perf: catches the first share repeating the access reads")
def test_first_share_sync_can_return_access_with_one_set_of_reads(shared, backend):
    pid, _, _ = shared
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        response = app.post(f"/v1/plans/{pid}/sync", json={"include_access": True})
    assert response.status_code == 200, response.text
    assert response.json()["access"]["shared"]
    assert sorted(backend.paths()) == sorted([f"GET {BASE}", f"GET {DESIGN}", f"GET {DESIGN}/people"])


def test_overlapping_sync_recovers_names_for_a_newly_pulled_thread(shared, backend, db):
    pid, library, net = shared
    _add_teammate_comment(library)
    directory = f"GET {DESIGN}/people"
    backend.routes[directory] = lambda f, h: (503, {"error": "unavailable"})
    assert shared_docs.sync(db, pid, **net)["pulled"]

    older_is_waiting, release_older = Event(), Event()

    def older_names(form, headers):
        older_is_waiting.set()
        release_older.wait()
        return 200, {"people": [{"id": "u_e", "display_name": "Dana"}]}

    def background_sync():
        worker_db = DB()
        try:
            return shared_docs.sync(worker_db, pid, **net)
        finally:
            worker_db.conn.close()

    backend.routes[directory] = older_names
    with ThreadPoolExecutor(max_workers=1) as pool:
        older = pool.submit(background_sync)
        # Also wake the test if the older sync exits before requesting names.
        older.add_done_callback(lambda _: older_is_waiting.set())
        try:
            older_is_waiting.wait()
            if older.done():
                older.result()
                pytest.fail("The older sync finished before requesting names")
            _add_teammate_comment(library, thread=2, author="u_f")
            backend.routes[directory] = lambda f, h: (
                200, {"people": [{"id": "u_f", "display_name": "Alex"}]})

            def newer_design(form, headers):
                # The newer sync has read the pending token. Let the older sync clear it before the pull.
                release_older.set()
                older.result()
                return 200, library.view()

            backend.routes[f"GET {DESIGN}"] = newer_design
            with TestClient(build_app(TOKEN), headers=AUTH) as app:
                response = app.post(f"/v1/plans/{pid}/sync", json={"include_access": True})
            assert response.status_code == 200, response.text
            assert len(response.json()["threads"]) == 2
            assert "Alex" not in [row["author_name"] for row in response.json()["threads"]]
        finally:
            release_older.set()

    backend.calls.clear()
    shared_docs.sync(db, pid, **net)
    assert backend.paths() == [f"GET {DESIGN}", directory]
    assert "Alex" in [row["author_name"] for row in plan_docs.fields(db, plans.get(db, pid))["threads"]]


def test_first_share_sync_applies_design_when_metadata_is_unavailable(shared, backend, db):
    pid, library, _ = shared
    _add_teammate_comment(library)
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Use a dedicated host.")
    backend.routes[f"GET {BASE}"] = lambda f, h: (503, {"error": "unavailable"})
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        response = app.post(f"/v1/plans/{pid}/sync", json={"include_access": True})
        assert response.status_code == 200, response.text
        assert "access" not in response.json()
        assert len(response.json()["threads"]) == 2
        assert f"GET {BASE}" in backend.paths()
        assert f"POST {DESIGN}/comments" in backend.paths()

        backend.routes[f"GET {DESIGN}"] = lambda f, h: (403, {"error": "forbidden"})
        refused = app.post(f"/v1/plans/{pid}/sync", json={"include_access": True})
    assert refused.status_code == 403
    assert shared_docs.link(db, pid)["access_refused"] == "forbidden"


@pytest.mark.variant("perf: catches a commenter waiting out a names call that always refuses")
def test_commenter_open_overlaps_title_and_design_without_asking_for_names(shared, backend):
    _, library, net = shared
    library.author = "u_author"
    library.permissions["user_1"] = {"can_comment": True, "can_edit": False}
    backend.routes[f"GET {DESIGN}/people"] = lambda f, h: (403, {"error": "forbidden"})
    paths = [f"GET {BASE}", f"GET {DESIGN}"]
    spans = _library_wave(backend, *paths)
    got = shared_reader.read(DOC, **net)
    assert got["title"] == library.title and got["can_comment"] and not got["can_edit"]
    assert sorted(backend.paths()) == sorted(paths)
    assert max(spans.values()) + 150 == 150  # simulated wall time


@pytest.mark.variant("editors still receive names and the directory overlaps title enrichment")
def test_editor_open_overlaps_names_with_an_outstanding_title(shared, backend):
    _, library, net = shared
    library.permissions["user_1"] = {"can_edit": True}
    backend.routes[f"GET {DESIGN}/people"] = lambda f, h: (
        200, {"people": [{"id": "u_e", "display_name": "Dana"}]})
    spans = _library_wave(backend, f"GET {BASE}", f"GET {DESIGN}/people")
    got = shared_reader.read(DOC, **net)
    assert got["can_edit"] and got["teammate_names"] == {"u_e": "Dana"}
    assert max(spans.values()) + 150 == 150


@pytest.mark.variant("perf: catches credentials loaded once per layer again")
def test_shared_access_loads_credentials_once_per_request(shared, monkeypatch):
    pid, _, net = shared
    reads = []
    load = net["store"].load

    def counted():
        reads.append(None)
        return load()

    monkeypatch.setattr(net["store"], "load", counted)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        for expected in (1, 2):
            response = app.get(f"/v1/plans/{pid}/access")
            assert response.status_code == 200, response.text
            assert len(reads) == expected
