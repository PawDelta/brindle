"""Copies of a shared plan that the Library's answers handed back wrongly (PR #640, fourth review): a
released copy brought back by the claim of a later Build, a sync read in the second a release landed,
and a running report whose answer was lost before a body the Library refuses."""

import json
from pathlib import Path

import pytest

from brindle import plan_progress, plans
from brindle import plan_ownership as po
from brindle.pro import analysis_docs as ad
from brindle.pro import auth
from brindle.service.errors import ServiceError
from test_plan_take import DOC, board, briefs  # noqa: F401 - board is a fixture
from test_plan_taken import SCHEMA, built_here, checkout, launch, library, mine, ownership  # noqa: F401 - fixtures
from test_plans import session  # noqa: F401 - a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
RELEASED = ownership("release")         # released by this account (Priya), after the first claim


def test_rebuild_after_release_publishes_once(db, board, monkeypatch):
    first = po.build_from_board(db, DOC, 3)
    po.apply_ownership(db, first["plan_id"], RELEASED)          # the release lands: this copy is taken
    assert plans.get(db, first["plan_id"])["state"] == po.TAKEN
    replay, held, sent = ad._call, {}, []

    def call(method, path, body=None, **kw):    # the Library after a second Build: the new claim, on every read
        if path.endswith("/progress"):
            sent.append(body)
            return 200, {"ownership": held}
        status, resp = replay(method, path, body, **kw)
        if method == "POST":
            block, later = resp["ownership"], RELEASED["last_release"]["at"] + 100
            held.update({**block, "owner": {**block["owner"], "since": later},
                         "build": {**block["build"], "at": later}, "last_release": RELEASED["last_release"]})
            return status, {"ownership": held}
        return status, ({**resp, "ownership": held} if method == "GET" and path.endswith("/design") else resp)
    monkeypatch.setattr(ad, "_call", call)
    second = po.build_from_board(db, DOC, 3)                    # Build pressed again: a copy of its own
    told = briefs(db, first["session"])
    po.refresh_taken(db)                                        # the background pass reads the taken copy
    assert plans.get(db, first["plan_id"])["state"] == po.TAKEN
    assert briefs(db, first["session"]) == told                 # its supervisor isn't told it's theirs again
    assert plan_progress.built_here(db, board.me) == [second["plan_id"]]
    assert plan_progress.sweep(db, board.me) == 1
    assert [b["session"] for b in sent] == [second["session"]]


@pytest.mark.variant("fails on base: a stale block dated in the release's own second ties its stamp; every other "
                     "test runs the stale guard's lines with the times apart, so none sees the tie")
def test_a_sync_read_in_the_second_a_release_landed_leaves_the_build_released(db, session, library):
    boss, _ = session
    pid = built_here(db, boss)
    second = RELEASED["last_release"]["at"]
    # The build claimed and released within one server second; the sync's GET read it claimed.
    stale = mine(ownership("progress"))
    stale = {**stale, "owner": {**stale["owner"], "since": second}, "build": {**stale["build"], "at": second}}
    po.apply_ownership(db, pid, stale)
    po.release(db, "doc")
    po.at_sync(db, pid, {"rev": 1, "ownership": stale})          # the delayed sync goes on
    assert plans.get(db, pid)["state"] == po.TAKEN
    assert plan_progress.built_here(db, "me") == []


def test_a_release_after_a_running_report_whose_reply_was_lost_hands_its_workers_on(db, session, library, checkout,
                                                                                    monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    replay = ad._call

    def reply_lost(method, path, body=None, **kw):      # the report lands on the Library; its answer never comes
        status, resp = replay(method, path, body, **kw)
        if path.endswith("/progress"):
            raise auth.TransportError("connection reset", network=auth.NETWORK_OFFLINE)
        return status, resp
    monkeypatch.setattr(ad, "_call", reply_lost)
    assert plan_progress.publish_progress(db, pid) is False     # the Library holds schema working
    # From here every body the board makes names a worker the built revision lacks: 422, as the server does.
    db.conn.execute("UPDATE plan_revisions SET split=? WHERE plan_id=?",
                    (json.dumps([*SCHEMA, {"id": "ghost", "title": "Ghost"}]), pid))

    def invalid_worker(method, path, body=None, **kw):
        if path.endswith("/progress") and any(w["id"] != "schema" for w in body["workers"]):
            reply = json.loads((FIXTURES / "progress.invalid_worker.json").read_text())
            return reply["status"], reply["body"]
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", invalid_worker)
    answers = []
    for _ in range(3):
        try:
            po.release(db, "doc", stop_workers=True)
        except ServiceError as e:
            answers.append(e.code)
            continue
        answers.append("released")
        break
    assert answers[-1] == "released", answers
    assert [c[2] for c in library if c[1] == "progress"][-1]["workers"] == [{"id": "schema", "state": "queued"}]


@pytest.mark.variant("An older retained share can mask the current import of the same Library document")
def test_library_opens_live_reimport_after_session_removal(db, board, monkeypatch):
    from types import SimpleNamespace

    from brindle.daemon import routes_actions, routes_read
    from brindle.pro import shared_docs
    from test_plan_retention_reader import reader

    monkeypatch.setattr(routes_actions, "_docs_entitlement", lambda repo: SimpleNamespace(sub=board.me))
    monkeypatch.setattr(routes_read, "own_scope", lambda repo: {"id": board.me})
    monkeypatch.setattr(shared_docs, "account", lambda: board.me)
    first = po.build_from_board(db, DOC, 3)
    db.delete_agent(first["session"])
    assert po.card_tasks(db, DOC) is None
    path = f"/v1/library/designs/{DOC}/plan"
    with reader() as client:
        assert client.get(path).json()["id"] == first["plan_id"]
        second = po.build_from_board(db, DOC, 3)
        sent = []

        def progress(method, path, body=None, **kw):
            if path.endswith("/progress"):
                sent.append(body["session"])
                return 200, {}
            raise AssertionError(path)

        monkeypatch.setattr(ad, "_call", progress)
        plan_progress.sweep(db, board.me)
        assert sent == [second["session"]]
        assert po.card_tasks(db, DOC) is not None
        monkeypatch.setattr(shared_docs, "account", lambda: "other")
        assert po.card_tasks(db, DOC) is None
        assert client.get(path).json()["id"] == second["plan_id"]
        db.conn.execute("UPDATE plan_shares SET access_refused=1 WHERE plan_id=?", (second["plan_id"],))
        assert client.get(path).status_code == 404
        docs = [{"doc_id": DOC}]
        assert routes_read._with_plan_repos(db, docs, None) == docs
