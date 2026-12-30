import pytest

from brindle import mcp_server, plan_progress, plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.supervisor_recovery import complete_plan_card
from test_plans import PLAN, git_session, session  # noqa: F401 - fixtures
from plan_drafts import waiting_draft


def test_direct_plan_card(db, git_session):
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError

    boss, started = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "schema", "title": "Schema", "test": "python -m pytest tests/test_schema.py"},
    ], plan_id=waiting_draft(db)).split()[2]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    summary = "Added the presets schema."
    complete_plan_card(pid, "schema", 1, summary)
    complete_plan_card(pid, "schema", 1, summary)
    with pytest.raises(ToolError):
        complete_plan_card(pid, "schema", 1, "Different work")
    assert plans.direct_completions(db, pid) == {"schema": summary}
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert not started
    [card] = plans._board(db, plans.get(db, pid))
    assert (card["state"], card["test_state"]) == ("merged", "not run")
    plans.start_draft(db, pid, author="supervisor")
    assert plans.direct_completions(db, pid) == {"schema": summary}
    assert plan_progress.body(db, pid, 1)["workers"] == [{"id": "schema", "state": "merged"}]
    plans.decide(db, pid, plans.get(db, pid)["rev"], True, approval=PERSON_IN_APP, then_build=True)
    with pytest.raises(ToolError):
        complete_plan_card(pid, "schema", 1, summary)
    assert plans._board(db, plans.get(db, pid))[0]["state"] == "merged"
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert not started
