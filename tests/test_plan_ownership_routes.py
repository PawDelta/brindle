"""The daemon's board routes for plan ownership (docs/design/plan-ownership/spec.md 2.2): each
sends the server the request its contract fixture holds and answers the app with the local
fixture, a refusal passed on with who won the race."""

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from brindle.daemon.app import build_app
from brindle.pro import analysis_docs as ad
from test_plan_link import written_plan
from test_plan_take import board  # noqa: F401 - fixture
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
