"""Releases and assigns of a build held here that the Library answers wrongly from what it last
heard (PR #640, third review): a stale running report it keeps after refusing every later body,
and an earlier press's assignment that landed with its reply lost."""

import json
from pathlib import Path

import pytest

from brindle import plan_progress, plans
from brindle import plan_ownership as po
from brindle.pro import analysis_docs as ad
from brindle.pro import auth
from brindle.service.errors import ServiceError
from test_plan_taken import SCHEMA, built_here, checkout, launch, library  # noqa: F401 - fixtures
from test_plans import session  # noqa: F401 - a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"


@pytest.mark.variant("the Library keeps a stale running report and refuses every later body: the release "
                     "must still be answered, not 409 task_running on every press; failed on base")
def test_a_release_after_a_stale_running_report_is_answered_by_the_server(db, session, library, checkout,
                                                                         monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    assert plan_progress.publish_progress(db, pid) is True      # the Library holds schema working
    # The built revision's split, as the Library knows it, is schema alone; from here every body the
    # board makes also names a worker it lacks, which it refuses (422 invalid_worker), as the server does.
    db.conn.execute("UPDATE plan_revisions SET split=? WHERE plan_id=?",
                    (json.dumps([*SCHEMA, {"id": "ghost", "title": "Ghost"}]), pid))
    replay = ad._call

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
    assert plans.get(db, pid)["state"] == po.TAKEN
    sent = [c[2] for c in library if c[1] == "progress"][-1]
    assert sent["workers"] == [{"id": "schema", "state": "queued"}]     # handed on, not running


def test_a_repeated_assign_refused_here_after_the_earlier_assignment_landed_is_told_as_landed(
        db, session, library, checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    replay, server = ad._call, {}

    def reply_lost(method, path, body=None, **kw):
        if path.endswith("/assign"):            # it lands on the Library, and its answer never comes back
            status, resp = replay(method, path, body, **kw)
            assert status == 200
            server["ownership"] = resp["ownership"]
            raise auth.TransportError("connection reset", network=auth.NETWORK_OFFLINE)
        if path.endswith("/design") and server:
            return 200, {"rev": 1, "ownership": server["ownership"]}
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", reply_lost)
    try:
        po.assign(db, "doc", "u_jon", stop_workers=True, expected_owner="me")
    except ServiceError:
        pass
    assert server and db.get_workspace(ws.id) is None
    inbox = "SELECT body FROM inbox WHERE agent_id=? ORDER BY id"
    before = len(db.conn.execute(inbox, (boss.id,)).fetchall())
    # Pressed again: the org directory held here doesn't list Jon, which would refuse it on this machine;
    # the assignment is already in place, so it is answered as the server answers a repeat.
    got = po.assign(db, "doc", "u_jon", stop_workers=True, expected_owner="me", members={"me"})
    p = plans._row(db, pid)
    told = [r["body"] for r in db.conn.execute(inbox, (boss.id,)).fetchall()][before:]
    assert got["ownership"]["owner"]["id"] == "u_jon"
    assert p["state"] == po.TAKEN                       # the plan changed hands: the copy follows the Library
    assert [w["state"] for w in po.with_handover(db, p, plans._board(db, p))] == ["queued"]    # handed on
    assert [t for t in told if ws.branch in t]          # the supervisor is told where the stopped work is
