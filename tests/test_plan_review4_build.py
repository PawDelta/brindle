"""The board's Build and a build given up, as the fourth review of PR #640 found them: the author's
own approved plan, opened from the Library, builds from the one Build its reader shows; and a
signed-out Release or Assign stops no worker."""

import pytest

from brindle import plans
from brindle import plan_ownership as po
from brindle.pro import shared_docs
from brindle.service.dto import PlanOwnershipReplyDTO
from brindle.service.errors import ServiceError
from test_plan_taken import approved_shared_plan, built_here, checkout, launch, library  # noqa: F401 - fixtures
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
