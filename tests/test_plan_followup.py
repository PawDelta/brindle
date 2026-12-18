"""Additional comments on a revision already sent back to the supervisor."""

import pytest
from starlette.testclient import TestClient

from brindle import plans, visual_offers, wake
from brindle.daemon.app import build_app
from test_plans import AUTH, PLAN, TOKEN, session  # noqa: F401 - fixture


@pytest.mark.variant("a second send on the same redirected revision must deliver only the newly posted thread")
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The follow_up POST still returns 409 decided")
def test_follow_up_delivers_only_new_feedback_without_replacing_the_verdict(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN)["id"]
    path = f"/v1/plans/{pid}"
    comment = {"rev": 1, "anchor": {"kind": "section", "section": "s1"}}
    redirect = {"rev": 1, "approved": False, "picks": {}, "comments": [], "note": ""}
    first = "Explain how existing presets migrate."
    extra = "Keep presets private to each org."
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(path + "/comments", json={**comment, "text": first}).status_code == 200
        original = client.post(path + "/decide", json=redirect).json()
        assert original["state"] == "redirected"
        decision = plans.get(db, pid)["decision"]
        assert first in wake.take(db, boss)[0]

        posted = client.post(path + "/comments", json={**comment, "text": extra})
        assert posted.status_code == 200
        assert wake.take(db, boss) is None
        sent = client.post(path + "/decide", json={**redirect, "follow_up": True})
        assert sent.status_code == 200, sent.text
        plan = sent.json()
        assert plan["state"] == "redirected" and plan["verdict"] == original["verdict"]
        assert plans.get(db, pid)["decision"] == decision
        assert {t["text"] for t in plan["threads"] if t["sent"]} == {first, extra}
        prompt, messages = wake.take(db, boss)
        assert len(messages) == 1 and prompt.count(extra) == 1 and first not in prompt
        client.post(path + "/decide", json={**redirect, "follow_up": True})
        assert wake.take(db, boss) is None
