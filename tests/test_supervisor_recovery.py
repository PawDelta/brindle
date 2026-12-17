import pytest

from brindle import mcp_server, plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.supervisor_recovery import complete_plan_card
from test_plans import PLAN, session  # noqa: F401 - fixture


@pytest.mark.xfail(strict=True, raises=ModuleNotFoundError, reason="plan_completion pending")
def test_direct_plan_card(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "schema", "title": "Schema", "test": "python -m pytest tests/test_schema.py"},
    ]).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    complete_plan_card(pid, "schema", 1, "Added the presets schema.")
    [card] = plans._board(db, plans.get(db, pid))
    assert (card["state"], card["test_state"]) == ("merged", "not run")
    plans.start_draft(db, pid, author="supervisor")
    plans.decide(db, pid, plans.get(db, pid)["rev"], True, approval=PERSON_IN_APP, then_build=True)
    assert plans._board(db, plans.get(db, pid))[0]["state"] == "queued"
