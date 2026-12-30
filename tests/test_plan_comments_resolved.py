from types import SimpleNamespace

import pytest

from starlette.testclient import TestClient

from brindle import plan_docs, plans, visual_offers
from brindle.daemon.app import build_app
from test_plans import AUTH, TOKEN, session, work  # noqa: F401 - fixtures
from plan_drafts import waiting_draft


@pytest.mark.variant("reopening must clear who resolved the thread and when")
def test_resolve_records_the_person_and_time_and_reopen_clears_both(db, session, monkeypatch):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Draft\n\n## Context\n\nAn event outbox.", plan_id=waiting_draft(db))["id"]
    tid = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "context"}, "Check retention.")
    plans.reply(db, boss, pid, tid, "Retention is seven days.")
    at = 1234.5
    monkeypatch.setattr(plan_docs, "time", SimpleNamespace(time=lambda: at))

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        path = f"/v1/plans/{pid}/threads/{tid}/resolve"
        response = client.post(path)
        assert response.status_code == 200
        [thread] = response.json()["threads"]
        assert (thread["status"], thread["resolved_by"]) == ("resolved", plan_docs.PERSON)
        assert thread["resolved_at"] == at

        response = client.post(path, json={"resolved": False})
        assert response.status_code == 200
        [thread] = response.json()["threads"]
        assert thread["status"] == "open"
        assert thread.get("resolved_by") is None and thread.get("resolved_at") is None
        stored = db.conn.execute("SELECT resolved_by, resolved_at FROM plan_threads WHERE id=?", (tid,)).fetchone()
        assert tuple(stored) == (None, None)
