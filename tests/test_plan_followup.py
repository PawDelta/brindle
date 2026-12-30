"""Additional comments on a revision already sent back to the supervisor."""

import pytest
from starlette.testclient import TestClient

from brindle import plans, visual_offers, wake
from brindle.daemon.app import build_app
from brindle.db import PERSON_SENDER
from brindle.pro import shared_docs
from test_plans import AUTH, DECISIONS, PLAN, TOKEN, session  # noqa: F401 - fixture
from plan_drafts import waiting_draft


@pytest.mark.variant("a signed-out plan must reject a later sign-in just as a named owner rejects another account")
@pytest.mark.parametrize("account", ["owner", None])
def test_follow_up_delivers_only_new_feedback_without_replacing_the_verdict(db, session, monkeypatch, account):
    boss, _ = session
    monkeypatch.setattr(shared_docs, "account", lambda: account)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, DECISIONS, plan_id=waiting_draft(db))["id"]
    path = f"/v1/plans/{pid}"
    comment = {"rev": 2, "anchor": {"kind": "section", "section": "s1"}}
    redirect = {"rev": 2, "approved": False, "picks": {}, "comments": [], "note": ""}
    follow = {**redirect, "follow_up": True}
    first = "Explain how existing presets migrate."
    extra = "Keep presets private to each org."
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        edit = {"rev": 1, "section": "s2", "before": "Two workers.", "after": "Three workers."}
        assert client.post(path + "/edit", json=edit).status_code == 200
        assert client.post(path + "/comments", json={**comment, "text": first}).status_code == 200
        assert client.post(path + "/decide", json=follow).status_code == 409
        original = client.post(path + "/decide", json={**redirect, "picks": {"d1": "repo"}}).json()
        assert original["state"] == "redirected"
        decision = plans.get(db, pid)["decision"]
        initial = wake.take(db, boss)[0]
        assert first in initial and "read_plan" in initial and DECISIONS[0]["title"] in initial

        posted = client.post(path + "/comments", json={**comment, "text": extra})
        assert posted.status_code == 200
        reply = {"parent": original["threads"][0]["id"], "text": "Include archived presets."}
        assert client.post(path + "/comments", json=reply).status_code == 200
        with monkeypatch.context() as other:
            other.setattr(shared_docs, "account", lambda: "another-account")
            assert client.post(path + "/decide", json=follow).status_code == 403
        pending = client.get(path).json()["threads"]
        assert {t["text"] for t in pending if not t["sent"]} == {extra}
        assert not pending[0]["replies"][0]["sent"]
        assert client.post(path + "/decide", json={**follow, "rev": 1}).status_code == 409
        assert client.post(path + "/decide", json={**follow, "picks": {"d1": "org"}}).status_code == 400
        assert wake.take(db, boss) is None
        sent = client.post(path + "/decide", json=follow)
        assert sent.status_code == 200, sent.text
        plan = sent.json()
        assert plan["state"] == "redirected" and plan["verdict"] == original["verdict"]
        assert plans.get(db, pid)["decision"] == decision
        assert {t["text"] for t in plan["threads"] if t["sent"]} == {first, extra}
        prompt, messages = wake.take(db, boss)
        assert len(messages) == 1 and prompt.count(extra) == 1 and first not in prompt
        assert messages[0].sender_id == PERSON_SENDER
        assert prompt.count(reply["text"]) == 1 and plan["threads"][0]["replies"][0]["sent"]
        assert "read_plan" not in prompt and DECISIONS[0]["title"] not in prompt
        assert client.post(path + "/decide", json={**follow, "approved": True}).status_code == 400
        assert client.post(path + "/decide", json=follow).status_code == 200
        assert wake.take(db, boss) is None
