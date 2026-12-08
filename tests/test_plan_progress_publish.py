"""Progress for the plan this machine builds, published to the Library (docs/design/plan-ownership-spec.md,
w8): each split worker's state from ``plans._board``, with the build claim it belongs to."""

import asyncio
import json

import pytest

from brindle import mcp_server
from brindle import plan_ownership as po
from brindle.pro import analysis_docs
from test_plan_taken import approved_shared_plan, ownership
from test_plans import session  # noqa: F401 - session is a fixture


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="w8 replaces plan_ownership.publish_progress")
def test_merging_a_plan_task_publishes_its_state_to_the_library(db, session, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    block = ownership("build")                  # a sync stored this machine's build claim
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.owner', json(?), '$.build', json(?))"
                  " WHERE plan_id=?", (json.dumps(block["owner"]), json.dumps(block["build"]), pid))
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    (link,) = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=?", (pid,)).fetchall()
    db.update_task(link["task_id"], state="merged")
    sent = []
    monkeypatch.setattr(analysis_docs, "_call", lambda method, path, body=None, **kw: (
        sent.append((method, path, body)) or (200, {"ownership": ownership("progress")})))
    assert po.publish_progress(db, pid) is True
    ((method, path, body),) = sent
    assert (method, path) == (po.SERVER_METHOD[po.PROGRESS], po.SERVER_PATH.format(doc_id="doc", action=po.PROGRESS))
    assert body["claim"] == block["build"]["at"]
    assert body["workers"] == [{"id": "schema", "state": "merged"}]
