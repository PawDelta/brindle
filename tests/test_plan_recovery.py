import json

import pytest

from brindle import inbox, plans, wake
from brindle.supervisor_recovery import recover_plan_delivery
from test_plans import session  # noqa: F401 - fixture


def test_recover_plan_delivery(db, session, monkeypatch):
    from dataclasses import replace

    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Org presets")
    assert db.open_plan_offer(boss.id, "Org presets", plans.OFFER_OPEN + "offer")
    plans.answer_offer(db, boss.id, "offer", False)  # Headless delivery leaves the decision pending.
    [decision] = db.conn.execute("SELECT id, body FROM inbox WHERE agent_id=?", (boss.id,))
    unrelated = db.enqueue(boss.id, "Another update", None)
    db.update_agent(boss.id, headless=0)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(inbox, "usable", lambda agent: True)
    sent = []

    def deliver(agent, text, sender):
        sent.append(text)
        return True

    monkeypatch.setattr(inbox, "send", deliver)
    recover_plan_delivery()
    recover_plan_delivery()
    assert sent == [decision["body"]]
    assert db.message_delivered(decision["id"]) and not db.message_delivered(unrelated)

    # The next decision changes hands after selection, before the inbox claim.
    db.add_agent(replace(boss, id="successor"))
    with db.tx() as c:
        mid = plans._queue_message(c, boss.id, plans.OFFER_NO, plan_id=None)

    def transfer(agent):
        db.conn.execute("UPDATE inbox SET agent_id='successor' WHERE id=?", (mid,))
        return True

    monkeypatch.setattr(inbox, "usable", transfer)
    monkeypatch.setattr(inbox, "send", lambda *a, **kw: pytest.fail("delivered after handover"))
    recover_plan_delivery()
    assert db.pending_count("successor") == 1


@pytest.mark.variant("a partial pane delivery owns the draft while the separate plan-first decision stays pending")
def test_recover_plan_delivery_pulls_only_unclaimed_messages(db, session, monkeypatch):
    boss, _ = session
    db.add_autopilot(boss.id)
    db.update_autopilot(boss.id, goal="Org presets")
    assert db.open_plan_offer(boss.id, "Org presets", plans.OFFER_OPEN + "offer")
    plans.answer_offer(db, boss.id, "offer", True)
    plan_id = plans.holding(db, boss.id)["id"]
    offer, draft = db.conn.execute("SELECT id, body FROM inbox WHERE agent_id=? ORDER BY id", (boss.id,))
    decision = draft["id"]
    db.update_agent(boss.id, provider="codex", headless=0)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(inbox, "usable", lambda agent: False)
    db.pop_pending(boss.id, lambda msg: json.dumps({"message_id": msg.id, "stage": "body"}),
                   message_id=decision)
    assert not json.loads(recover_plan_delivery(plan_id))["messages"]
    assert not db.message_delivered(decision)
    assert db.pane_delivery_holds(boss.id)
    db.set_mark(boss.id, "pane-delivery", None)
    assert json.loads(recover_plan_delivery(plan_id))["messages"] == [draft["body"]]
    assert not json.loads(recover_plan_delivery(plan_id))["messages"]
    assert db.message_delivered(decision) and not db.message_delivered(offer["id"])
    # A pane-only supervisor can still recover the unclaimed offer without a native inbox.
    db.update_agent(boss.id, provider="claude")
    assert json.loads(recover_plan_delivery())["messages"] == [
        "brindle delivered this message from the person running brindle:\n" + offer["body"]]
    assert db.message_delivered(offer["id"])
