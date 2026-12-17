import pytest

from brindle import inbox, plans, wake
from brindle.supervisor_recovery import recover_plan_delivery
from test_plans import session  # noqa: F401 - fixture


@pytest.mark.xfail(strict=True, raises=ModuleNotFoundError, reason="plan_recovery pending")
def test_recover_plan_delivery(db, session, monkeypatch):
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
