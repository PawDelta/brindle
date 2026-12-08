"""Progress for the plan this machine builds, published to the Library (docs/specs/plan-ownership.md,
w8): each split worker's state from ``plans._board``, with the build claim it belongs to."""

import pytest

from brindle import plan_ownership as po
from brindle import plans
from brindle.pro import analysis_docs
from test_plan_taken import approved_shared_plan, ownership
from test_plans import session  # noqa: F401 - session is a fixture


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="w8 replaces plan_ownership.publish_progress")
def test_merging_a_plan_task_publishes_its_state_to_the_library(db, session, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    sent = []
    monkeypatch.setattr(analysis_docs, "_call", lambda method, path, body=None, **kw: (
        sent.append(po.request(po.PROGRESS, "doc", body)) or (200, {"ownership": ownership("progress")})))
    assert po.publish_progress(db, pid) is True
    (request,) = sent
    assert request["method"] == "PUT" and request["path"] == po.SERVER_PATH.format(doc_id="doc", action="progress")
    states = {w["id"]: w["state"] for w in plans._board(db, plans.get(db, pid))}
    assert {w["id"]: w["state"] for w in request["body"]["workers"]} == states
