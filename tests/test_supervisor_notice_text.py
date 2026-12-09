"""supervisor_notice_text: a supervisor's wake notice carries the messages
themselves, marked read, instead of a line telling it to call read_messages;
with the setting off the notice is unchanged."""

import json
from pathlib import Path

import pytest

from brindle import agents
from test_message_pull import boss  # noqa: F401 - fixture


@pytest.fixture
def pushed(monkeypatch):
    """(text, sender) of each delivery that reached the supervisor."""
    out = []

    def deliver(db, agent, message_id, text, sender_id):
        out.append((text, sender_id))
        db.mark_delivered(message_id)
        return True

    monkeypatch.setattr(agents, "_deliver_to_inbox", deliver)
    return out


def _send(db, how, body):
    """One message from worker w1 to the supervisor, the way ``how`` sends it."""
    if how == "message":
        agents.send_message(db, "boss", body, sender_id="w1")
    else:   # a worker's report: stored held, then the supervisor is told
        db.enqueue_held("boss", body, "w1")
        agents._notify_supervisor(db, db.get_agent("boss"))


@pytest.mark.parametrize("how,on", [
    ("message", True),
    pytest.param("report", True, marks=pytest.mark.variant(
        "a report reaches the supervisor through _notify_supervisor, a second place the notice is built")),
    ("message", False),
])
def test_supervisor_notice_carries_the_message_text(db, boss, pushed, how, on):  # noqa: F811
    (Path(boss.repo_root) / ".brindle").mkdir(exist_ok=True)
    (Path(boss.repo_root) / ".brindle" / "config.json").write_text(json.dumps({"supervisor_notice_text": on}))
    _send(db, how, "the result: all tests pass")
    if not on:
        [(text, sender)] = pushed
        assert "Call read_messages" in text and "the result" not in text and sender is None
        assert [m.body for m in db.read_held("boss")] == ["the result: all tests pass"]
        return
    long = "x" * (agents.NOTICE_TEXT_LIMIT + 500) + "TAIL"
    _send(db, how, long)
    (first, sender), (second, _) = pushed
    assert "the result: all tests pass" in first and sender == "w1"   # framed as the worker's, not brindle's
    assert "TAIL" not in second
    assert db.read_held("boss") == []   # both marked read: no read_messages call needed
    message_id = int(second.rsplit("message_id=", 1)[1].split(")")[0])
    assert "TAIL" in agents.full_message(db, "boss", message_id)
