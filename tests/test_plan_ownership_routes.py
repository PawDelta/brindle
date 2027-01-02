"""The daemon's board routes for plan ownership (docs/design/plan-ownership/spec.md 2.2): each
sends the server the request its contract fixture holds and answers the app with the local
fixture, a refusal passed on with who won the race."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import plan_docs, plans
from brindle import plan_ownership as po
from brindle.daemon.app import build_app
from brindle.pro import analysis_docs as ad
from test_plan_link import written_plan
from test_plan_take import VIEW, board  # noqa: F401 - board is a fixture
from test_plan_taken import approved_shared_plan, mine, ownership
from test_plans import AUTH, TOKEN, session  # noqa: F401 - session is a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"


def fixture(name: str, local: bool = False) -> dict:
    return json.loads(((FIXTURES / "local" if local else FIXTURES) / f"{name}.json").read_text())


def server_request(action: str) -> dict:
    """The server request the app's local one becomes: with the owner the app showed
    (``expected_owner``) where the contract has that request; a plan not built here sends no work done."""
    named = FIXTURES / f"{action}.request.expected_owner.json"
    request = json.loads(named.read_text()) if named.exists() else fixture(f"{action}.request")
    return {**request, "body": {k: v for k, v in request["body"].items() if k not in ("done", "branches")}}


@pytest.mark.parametrize("action, answer", [
    ("take", "reply"),
    ("assign", "reply"),
    ("release", "reply"),
    ("admin-release", "reply"),
    ("move", "reply"),
    pytest.param("take", "taken", marks=pytest.mark.variant(
        "a refusal reaches the app with its status, code and holder, never as a 500")),
])
def test_board_route_sends_the_contract_request_and_answers_the_app(db, monkeypatch, action, answer):
    request, server = server_request(action), fixture(f"{action}.{answer}")
    sent = []

    def call(method, path, body=None, **kw):
        sent.append({"method": method, "path": path, "body": body})
        return server["status"], server["body"]

    monkeypatch.setattr(ad, "_call", call)
    local_request, local = fixture(f"{action}.request", True), fixture(f"{action}.{answer}", True)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        got = app.post(local_request["path"], json=local_request["body"])
    assert sent == [request]
    assert (got.status_code, got.json()) == (local["status"], local["body"])


@pytest.mark.variant("the route the Inbox and `brindle plans ship` use for a plan never shared: by plan id, "
                     "with no Library and no ownership in the answer")
def test_plan_ship_route_marks_a_never_shared_plan_and_moves_it_back(db, session):
    pid = written_plan(db, session[0])
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        got = [app.post(f"/v1/plans/{pid}/ship", json={"to": to}).json() for to in ("shipped", "approved")]
    assert [(g["plan_id"], g["phase"], g.get("ownership")) for g in got] == [
        (pid, "shipped", None), (pid, "approved", None)]


def test_board_build_route_answers_the_imported_plan_and_its_session(db, board):
    local_request, local = fixture("build.request", True), fixture("build.reply", True)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        got = app.post(local_request["path"], json=local_request["body"])
    assert got.status_code == 200
    body = got.json()
    assert body["ownership"] == local["body"]["ownership"] and body["session"] == board.sessions[0]
    assert db.conn.execute("SELECT root_id FROM plans WHERE id=?", (body["plan_id"],)).fetchone()[0] == body["session"]


@pytest.mark.variant("a plan still with its new holder, which has no `returned` event to go by; and an author whose "
                     "plan never left keeps the local numbers, whatever the Library lists")
def test_taken_plan_read_uses_library_history_instead_of_stale_local_versions(db, session, monkeypatch):
    """Issue #858: once handed off (`taken`), routes_read omits stale local_versions so Library history wins."""
    from brindle.daemon import routes_read

    pid = written_plan(db, session[0])
    with db.tx() as c:
        c.execute("UPDATE plans SET library_doc_id='doc_taken' WHERE id=?", (pid,))
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev)"
                  " VALUES (?, 'doc_taken', 'u_author', 7, 1)", (pid,))
        c.execute("DELETE FROM plan_versions WHERE plan_id=?", (pid,))
        c.executemany("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                      " VALUES (?, ?, 1, ?, 'person', 1, ?)",
                      [(pid, 5, "archived", 6), (pid, 6, "approved", 7)])
    monkeypatch.setattr(routes_read, "own_scope", lambda repo: {"id": "u_author"})
    [live] = routes_read._with_plan_repos(db, [{"doc_id": "doc_taken", "latest_version": 6}], None)
    assert [v["version"] for v in live["local_versions"]] == [6, 5]

    with db.tx() as c:
        c.execute("UPDATE plans SET state='taken' WHERE id=?", (pid,))
    [taken] = routes_read._with_plan_repos(db, [{"doc_id": "doc_taken", "latest_version": 7}], None)
    assert taken["kind"] == "design"
    assert "local_versions" not in taken


@pytest.fixture
def library_plan(monkeypatch):
    """The Library's copy of the plan, approved up to Version 8 (9 was withdrawn): its design view, what
    it answers and the paths read."""
    from brindle.daemon import routes_read

    view = {**VIEW, "rev": 9, "latest_version": 8, "versions": [
        *({"version": n, "rev": n + 1, "state": "archived"} for n in (5, 6, 7)),
        {"version": 8, "rev": 9, "state": "approved"}, {"version": 9, "rev": 10, "state": "withdrawn"}]}
    answers = {"/analysis-docs/doc": {"doc_id": "doc", "design": view}, "/analysis-docs/doc/design": view,
               "/analysis-docs/doc/design/revisions/8": {
                   **VIEW, "rev": 8, "markdown": "# Org presets\n\n## Summary\n\nThe teammate's seventh."}}
    reads = []

    def call(method, path, body=None, **kw):
        if path.startswith("/analysis-docs/"):      # not the settings an approval's own save reads
            reads.append(path)
        return (200, answers[path]) if path in answers else (404, {"error": "not_found"})

    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (client, store))
    monkeypatch.setattr(ad, "require_entitlement", lambda store=None: SimpleNamespace(
        sub="me", org_id="org_1", features=()))
    monkeypatch.setattr(routes_read, "own_scope", lambda repo: {"id": "me"})
    monkeypatch.setattr(routes_read, "docs_api", lambda method, path, **kw: call(method, path)[1])
    return SimpleNamespace(view=view, reads=reads, answers=answers)


def approved_at_six(db, boss, held=((5, 6), (6, 7))) -> str:
    """The author's own copy, which holds Versions 5 and 6 only (``held``: each version and its Library revision)."""
    pid = approved_shared_plan(db, boss)
    with db.tx() as c:
        c.execute("DELETE FROM plan_versions WHERE plan_id=?", (pid,))
        c.executemany("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                      " VALUES (?, ?, 1, ?, 'person', 1, ?)",
                      [(pid, n, "approved" if n == held[-1][0] else "archived", rev) for n, rev in held])
    return pid


@pytest.fixture
def returned_plan(db, session, library_plan):
    """The author's own Version 6, passed to a teammate who approved 7 and 8 in the Library (and withdrew
    9), then handed back: its id and the Library paths read."""
    pid = approved_at_six(db, session[0])
    po.apply_ownership(db, pid, ownership("take"))
    assert plans.get(db, pid)["state"] == po.TAKEN
    po.apply_ownership(db, pid, mine(ownership("take")))
    assert plans.get(db, pid)["state"] == "open"
    return SimpleNamespace(id=pid, reads=library_plan.reads, answers=library_plan.answers)


def local_numbers(db, latest=8) -> list[int]:
    """The local version numbers the Library's list shows for the plan, over the Library's own."""
    from brindle.daemon import routes_read

    [doc] = routes_read._with_plan_repos(db, [{"doc_id": "doc", "latest_version": latest}], None)
    return [v["version"] for v in doc.get("local_versions", [])]


@pytest.mark.variant("a recovered copy has neither an origin nor a hand-back: only its imported first revision says so")
def test_a_recovered_draft_keeps_the_library_history_and_numbers(db, session, library_plan):
    """Issue #858: recovered text has no origin, so its first approval restarted at Version 1 and hid the rest."""
    pid = po.recover_draft(db, "doc", library_plan.view, root_id=session[0].id, owner="me", org_id="org_1")
    assert plans.ask_for_approval(db, pid, 1, asked_by=plan_docs.SUPERVISOR)["version"] == 8
    assert local_numbers(db) == []
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert "local_versions" not in app.get("/v1/analysis-docs/doc").json()
        assert "The teammate's seventh." in app.get(f"/v1/plans/{pid}/versions/7").json()["markdown"]


@pytest.mark.variant("the same author approving on another computer has no handoff event to signal new Library numbers")
def test_a_version_approved_on_another_computer_is_listed_and_opens(db, session, library_plan):
    """Issue #858: this computer's 6, 5 hid the author's own 7 and 8, on a plan that never changed hands."""
    pid = approved_at_six(db, session[0])
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        # Before the next sync: the document just read names them, and each opens.
        assert "local_versions" not in app.get("/v1/analysis-docs/doc").json()
        assert "The teammate's seventh." in app.get(f"/v1/plans/{pid}/versions/7").json()["markdown"]
        assert app.get(f"/v1/plans/{pid}/versions/12").status_code == 404
        assert app.get(f"/v1/plans/{pid}/versions/6").json()["version"] == 6
        assert local_numbers(db) == [6, 5]
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                      (json.dumps(library_plan.view["versions"]), pid))
        assert local_numbers(db) == []
        # The kept list names this copy's 6 as the Library's: it opens without asking, so offline too.
        library_plan.reads.clear()
        assert app.get(f"/v1/plans/{pid}/versions/6").json()["version"] == 6
        assert library_plan.reads == []


@pytest.mark.parametrize("held, asked_again, shown, following", [
    pytest.param(((4, None), (5, 6), (6, 7)), [], [8, 7, 6, 5, 4], 10, id="asked for before the plan was shared",
                 marks=pytest.mark.variant("the reported history: the local 4 must not hide 7 and 8, nor free 7")),
    pytest.param(((4, None), (10, 9)), [], [8, 7, 6, 5, 4], 11, id="the Library numbers a version held here differently",
                 marks=pytest.mark.variant("the Library's 8 must not be listed twice, as 10 too and above itself")),
    pytest.param(((4, None), (6, 7), (9, 10)), [], [8, 7, 6, 5, 4], 10, id="a version held here was withdrawn there",
                 marks=pytest.mark.variant("the local 4 must not bring the withdrawn 9 back as the newest version")),
    pytest.param(((4, None), (6, 7), (9, 10)), [{"version": 10, "rev": 10, "state": "asking"}],
                 [10, 8, 7, 6, 5, 4], 11, id="the withdrawn text was asked for again",
                 marks=pytest.mark.variant("listed once, by its new number, though its old one was withdrawn")),
])
def test_mixed_history_lists_opens_and_counts_both_computers_versions(db, session, library_plan, held, asked_again,
                                                                      shown, following):
    """Issue #858: one version only this computer has hid the 7 and 8 approved on another, and 7 was handed out again."""
    pid = approved_at_six(db, session[0], held)
    library_plan.view["versions"] += asked_again
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                  (json.dumps(library_plan.view["versions"]), pid))
    assert local_numbers(db) == shown
    assert plans._next_version(db.conn, pid) == following
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        detail = app.get("/v1/analysis-docs/doc").json()
        assert [v["version"] for v in detail["local_versions"]] == shown
        library_plan.reads.clear()
        opened = app.get(f"/v1/plans/{pid}/versions/4").json()      # only this computer has it
        assert opened["version"] == 4 and"The teammate's seventh." not in opened["markdown"]
        assert library_plan.reads == []
        assert "The teammate's seventh." in app.get(f"/v1/plans/{pid}/versions/7").json()["markdown"]
        if asked_again:     # its text is asked for again as 10: the withdrawn 9 still opens nothing
            assert app.get(f"/v1/plans/{pid}/versions/9").status_code == 404


@pytest.mark.parametrize("newest, opens", [
    pytest.param(((10, 9),), 200, id="the Library's 8 is this copy's 10",
                 marks=pytest.mark.variant("no revision is missing and no number clashes, yet 8 is the plan's latest")),
    pytest.param(((8, 9), (9, 10)), 404, id="its newest was withdrawn in the Library",
                 marks=pytest.mark.variant("a stale approval must bring back neither the row nor the text")),
    pytest.param(((8, 9), (10, None)), 200, id="its newest never reached the Library",
                 marks=pytest.mark.variant("listed first it would pass for the plan's latest version")),
])
def test_a_local_number_never_outranks_the_library_latest(db, session, library_plan, newest, opens):
    """Issue #858: with every version the Library lists held here too, this copy's own newest number led the list."""
    pid = approved_at_six(db, session[0], ((4, None), (5, 6), (6, 7), (7, 8), *newest))
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                  (json.dumps(library_plan.view["versions"]), pid))
    assert local_numbers(db) == [8, 7, 6, 5, 4]
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert app.get(f"/v1/plans/{pid}/versions/{newest[-1][0]}").status_code == opens
    assert newest[-1][0] in [v["version"] for v in db.plan_versions(pid)]      # nothing stored is dropped


@pytest.mark.parametrize("held, listed, synced", [
    pytest.param(((4, None), (6, 7), (7, None), (10, None)), None, 5, id="synced",
                 marks=pytest.mark.variant("both lists are known, and the local 7 still won")),
    pytest.param(((4, None), (6, 7), (7, 12), (10, None)), None, 0, id="never synced",
                 marks=pytest.mark.variant("with no list kept, a 7 frozen in the Library was taken to be its 7")),
    pytest.param(((4, None), (6, 7), (7, 12), (10, None)), None, 2,id="approved there since the last sync",
                 marks=pytest.mark.variant("the local 7 was frozen in the Library, but its number was counted here")),
    pytest.param(((4, None), (5, 8), (7, None), (10, None)), [{"version": 7, "rev": 8, "state": "approved"}], 1,
                 id="its text is held here under another number",
                 marks=pytest.mark.variant("this copy lacks no revision the Library lists, yet its 7 is another text")),
])
def test_version_collision_shows_the_library_text(db, session, library_plan, held, listed, synced):
    """Issue #858: this computer's own 7 was listed and opened in place of the 7 the Library has.
    ``synced``: how many of the Library's versions the last sync kept."""
    pid = approved_at_six(db, session[0], held)
    if listed:
        library_plan.view["versions"] = listed
    if synced:
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                      (json.dumps(library_plan.view["versions"][:synced]), pid))
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        rows = app.get("/v1/analysis-docs/doc").json()["local_versions"]
        seventh = app.get(f"/v1/plans/{pid}/versions/7").json()
        assert ([v["rev"] for v in rows if v["version"] == 7], seventh["rev"]) == ([8], 8)
        assert "The teammate's seventh." in seventh["markdown"]
        # Only this computer has a 10, which the Library doesn't: it opens as itself.
        assert "The teammate's seventh." not in app.get(f"/v1/plans/{pid}/versions/10").json()["markdown"]
        # The Library can't be read: refused, never this computer's 7 in its place.
        del library_plan.answers["/analysis-docs/doc/design"]
        unread = app.get(f"/v1/plans/{pid}/versions/7")
        assert unread.status_code >= 400 and "markdown" not in unread.json()


@pytest.mark.parametrize("synced", [
    pytest.param(True, marks=pytest.mark.variant("the kept list names 7 as withdrawn, of another text than the local 7")),
    pytest.param(False, marks=pytest.mark.variant("only the list just read says so")),
])
def test_a_number_the_library_withdrew_never_shows_the_local_text(db, session, library_plan, synced):
    """Issue #858: this computer's own 7 took the place of the other 7, which the Library withdrew."""
    pid = approved_at_six(db, session[0], ((4, None), (7, 12)))
    library_plan.view["versions"][2]["state"] = "withdrawn"
    if synced:
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                      (json.dumps(library_plan.view["versions"]), pid))
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        rows = app.get("/v1/analysis-docs/doc").json()["local_versions"]
        opened = app.get(f"/v1/plans/{pid}/versions/7")
    assert ([v["version"] for v in rows], opened.status_code) == ([8, 6, 5, 4], 404)


@pytest.mark.variant("every version withdrawn there leaves no latest to name, and listed this copy's numbers again")
def test_a_history_of_only_withdrawn_versions_lists_none_of_them(db, session, library_plan):
    approved_at_six(db, session[0])
    withdrawn = [{"version": n, "rev": n + 1, "state": "withdrawn"} for n in (5, 6)]
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?), '$.latest_version', NULL)",
                  (json.dumps(withdrawn),))
    assert local_numbers(db, None) == []


@pytest.mark.variant("the same account switched to another org reads that org's Library, not this share's")
def test_another_org_of_the_account_is_shown_no_local_numbers(db, session, library_plan, monkeypatch):
    from brindle.pro import license

    pid = approved_at_six(db, session[0])
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET org_id='org_1' WHERE plan_id=?", (pid,))
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(sub="me", org_id="org_2"))
    assert local_numbers(db) == []
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert "local_versions" not in app.get("/v1/analysis-docs/doc").json()


@pytest.mark.variant("After ownership returns, adopting version 8 must not let local versions 8 and 6 hide Library version 7")
def test_a_returned_plan_lists_the_versions_approved_while_it_was_away(db, returned_plan):
    """Issue #858: the local 6 masked 8, and once the plan's build adopted 8 the local 8, 6 still hid 7."""
    pid = returned_plan.id
    assert local_numbers(db) == []
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert "local_versions" not in app.get("/v1/analysis-docs/doc").json()
    assert local_numbers(db, None) == [6, 5]    # an older Library names no versions, so the author's are all there is
    with db.tx() as c:
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                  " VALUES (?, 8, 1, 'building', 'person', 1, 9)", (pid,))
    assert local_numbers(db) == []


@pytest.mark.variant("on return from a teammate a Library-only approval must open as archived and withdrawn numbers must stay unavailable")
def test_a_version_only_the_library_has_opens_read_only(db, returned_plan):
    pid, reads = returned_plan.id, returned_plan.reads
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert app.get(f"/v1/plans/{pid}/versions/6").json()["version"] == 6
        # Held here: only the Library's list is read, to check the number, and never its text.
        assert reads == ["/analysis-docs/doc/design"]
        got = app.get(f"/v1/plans/{pid}/versions/7")
        assert got.status_code == 200
        seventh = got.json()
        assert (seventh["plan_id"], seventh["version"], seventh["rev"], seventh["state"]) == (pid, 7, 8, "archived")
        assert "The teammate's seventh." in seventh["markdown"]
        # Withdrawn there, and never asked for.
        assert [app.get(f"/v1/plans/{pid}/versions/{n}").status_code for n in (9, 12)] == [404, 404]
        other_local_seventh(db, pid)
        assert "The teammate's seventh." in app.get(f"/v1/plans/{pid}/versions/7").json()["markdown"]


def other_local_seventh(db, pid) -> None:
    """A local 7 counted on from 6: another text than the 7 the Library lists."""
    with db.tx() as c:
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                  " VALUES (?, 7, 1, 'asking', 'person', 1, NULL)", (pid,))
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?)) WHERE plan_id=?",
                  (json.dumps([{"version": 7, "rev": 8, "state": "archived"}]), pid))


SEVENTH = "/analysis-docs/doc/design/revisions/8"


@pytest.mark.parametrize("share, answers, asked", [
    pytest.param("owner='someone'", {}, False, marks=pytest.mark.variant("shared by another account than is signed in")),
    pytest.param("org_id='org_2'", {}, False, marks=pytest.mark.variant("this account, signed in to another org")),
    pytest.param("access_refused='not_found'", {}, False, marks=pytest.mark.variant("the Library refused this account")),
    pytest.param(None, {SEVENTH: {**VIEW, "rev": 9}}, True, marks=pytest.mark.variant("another revision answered")),
    pytest.param(None, {SEVENTH: {"rev": 8, "markdown": " "}}, True, marks=pytest.mark.variant("no text answered, which would show an empty plan")),
    pytest.param(None, {SEVENTH: None}, True, marks=pytest.mark.variant("the revision's read failed")),
    pytest.param(None, {"/analysis-docs/doc/design": {"versions": [
        {"version": 7, "rev": 8, "state": "archived"}, {"version": 7, "rev": 9, "state": "archived"}]}}, True,
        marks=pytest.mark.variant("two texts listed as 7")),
])
def test_a_library_version_that_cant_be_read_shows_no_other_text(db, returned_plan, share, answers, asked):
    """Never the local 7 in its place, nor anything read for an account the plan isn't shared by."""
    other_local_seventh(db, returned_plan.id)
    if share:
        db.conn.execute(f"UPDATE plan_shares SET {share} WHERE plan_id=?", (returned_plan.id,))
    returned_plan.answers.update(answers)
    for path in [p for p, a in answers.items() if a is None]:
        del returned_plan.answers[path]
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        got = app.get(f"/v1/plans/{returned_plan.id}/versions/7")
    assert 400 <= got.status_code < 500 and "markdown" not in got.json()
    assert bool(returned_plan.reads) == asked


def test_a_plan_unshared_during_the_read_shows_nothing_from_the_library(db, returned_plan, monkeypatch):
    call = ad._call

    def unshared_meanwhile(method, path, *a, **kw):
        if path == SEVENTH:
            db.conn.execute("DELETE FROM plan_shares WHERE plan_id=?", (returned_plan.id,))
        return call(method, path, *a, **kw)

    monkeypatch.setattr(ad, "_call", unshared_meanwhile)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        assert app.get(f"/v1/plans/{returned_plan.id}/versions/7").status_code == 404
    assert SEVENTH in returned_plan.reads


LIBRARY_VERSIONS = [*({"version": n, "rev": n + 1, "state": "archived"} for n in (5, 6, 7, 8)),
                    {"version": 9, "rev": 10, "state": "withdrawn"}]


@pytest.mark.parametrize("returned, review, remote_rev, number", [
    pytest.param(True, {"draft": {"frozen": None}}, 11, 10,
                 id="the sync failed after the freeze, so no number is listed for it"),
    pytest.param(True, {}, 10, 10, id="no live draft, and the revision's only number was withdrawn",
                 marks=pytest.mark.variant("the listed number for this revision must not be handed out again")),
    pytest.param(True, {"versions": [{"version": 12, "rev": 11, "state": "asking"}]}, 11, 12,
                 id="no live draft, and the Library numbers the revision",
                 marks=pytest.mark.variant("the ask and the candidate must pass the revision to get its number")),
    pytest.param(False, {}, 11, 10, id="a plan that never left, with 7 and 8 approved on another computer",
                 marks=pytest.mark.variant("the author's own 7 from the other computer must not be handed out again")),
])
def test_an_ask_and_its_candidate_take_one_number(db, returned_plan, monkeypatch, returned, review, remote_rev,
                                                  number):
    """Issue #858: counting on from the local 6 reused the teammate's 7."""
    from brindle.pro import live_docs, shared_docs

    def unreachable(*a, **kw):
        raise RuntimeError("unreachable")

    pid = returned_plan.id
    cur = plan_docs.revision(db, pid)
    with db.tx() as c:
        if not returned:
            c.execute("DELETE FROM plan_history_events WHERE plan_id=? AND kind=?", (pid, po.RETURNED))
        c.execute("UPDATE plans SET rev=2 WHERE id=?", (pid,))
        c.execute("UPDATE plan_shares SET remote_rev=?, local_rev=2, review=? WHERE plan_id=?",
                  (remote_rev, json.dumps({"versions": LIBRARY_VERSIONS, **review}), pid))
        plan_docs.insert_revision(c, pid, 2, cur["author"], plan_docs.DRAFT, cur["lede"], cur["sections"],
                                  cur["markdown"], cur["decisions"], cur["split"], cur["ask"], [], 2.0)
    monkeypatch.setattr(live_docs, "unsent", lambda db, doc_id: False)
    monkeypatch.setattr(live_docs, "_library_freeze", lambda *a, **kw: 11)
    monkeypatch.setattr(shared_docs, "sync", unreachable)
    assert plans._candidate(db.conn, plans.get(db, pid), 2)["version"] == number
    assert plans.ask_for_approval(db, pid, 2, asked_by=plan_docs.SUPERVISOR)["version"] == number
