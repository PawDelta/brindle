"""The board's Build and a build given up, as the fourth review of PR #640 found them: the author's
own approved plan, opened from the Library, builds from the one Build its reader shows; and a
signed-out Release or Assign stops no worker."""

import pytest

from brindle import plans
from brindle import plan_ownership as po
from brindle.pro import shared_docs
from brindle.service.dto import PlanOwnershipReplyDTO
from brindle.service.errors import ServiceError
from test_plan_taken import (  # noqa: F401 - fixtures
    approved_shared_plan,
    built_here,
    checkout,
    launch,
    library,
    mine,
    ownership,
)
from test_plans import session  # noqa: F401 - a fixture


def test_own_approved_plan_builds_from_the_library(db, session, library, monkeypatch):
    boss, started = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    pid = approved_shared_plan(db, boss)
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    # The board's Build, at the Library's revision on the card: the plan written here is the one built.
    got = PlanOwnershipReplyDTO.model_validate(po.build_from_board(db, "doc", 1))      # as the route answers
    assert (got.plan_id, got.session) == (pid, boss.id)
    assert db.plan_versions(pid)[-1]["state"] == "building"
    assert ("POST", "build", {"rev": 1}) in library                 # claimed on the Library by its own Build
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1 and started == []     # no import


@pytest.mark.parametrize("action", ["release", "assign"])
def test_a_signed_out_hand_over_of_a_build_held_here_stops_no_worker(db, session, checkout, action):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    with pytest.raises(ServiceError) as e:      # no sign-in held: the Library's own check refuses it
        if action == "release":
            po.release(db, "doc", stop_workers=True)
        else:
            po.assign(db, "doc", "u_jon", stop_workers=True)
    assert db.get_workspace(ws.id) is not None and db.get_task("t_schema").state == "started"     # still running
    assert e.value.code == "not_entitled" and plans.get(db, pid)["state"] != po.TAKEN


@pytest.mark.parametrize("built", [
    False,
    pytest.param(True, marks=pytest.mark.variant("its build had begun: it goes back to that build")),
])
def test_build_on_a_plan_marked_shipped_moves_it_back_and_builds_it(db, session, library, monkeypatch, built):
    boss, _ = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    pid = built_here(db, boss) if built else approved_shared_plan(db, boss)
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    mark = {"stage": "shipped", "by": {"id": "me", "name": "Me"}, "at": 1796009000}
    held = mine(ownership("build" if built else "take"))
    po.apply_ownership(db, pid, {**held, "moved": mark, "last_move": mark})
    assert po.is_shipped(db, pid)
    library.append(("POST", "sign-offs", {}))           # signed before it was shipped
    claim = mine(ownership("build"))
    back = {**claim, "build": {**claim["build"], "rev": 1}, "moved": None,
            "last_move": {"stage": "approved", "by": mark["by"], "at": mark["at"] + 1}}
    real, claims = po._server, []

    def server(action, doc_id, body=None, **kw):
        if action != po.BUILD:
            return real(action, doc_id, body, **kw)
        claims.append(body)
        return back

    monkeypatch.setattr(po, "_server", server)
    po.build_from_board(db, "doc", 1)
    assert claims == [{"rev": 1}] and plans.phase(db, pid) == "building"
