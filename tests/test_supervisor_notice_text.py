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
    # The same short message again, back to back, must not read the same: Claude Code drops a repeat.
    _send(db, how, "the result: all tests pass")
    (first, sender), (again, _) = pushed
    assert "the result: all tests pass" in first and sender == "w1"   # framed as the worker's, not brindle's
    assert "the result: all tests pass" in again and again != first
    ids = [int(t.rsplit("message_id=", 1)[1].split(")")[0]) for t in (first, again)]
    assert [agents.full_message(db, "boss", i).count("the result: all tests pass") for i in ids] == [1, 1]
    assert ids[0] != ids[1]
    long = "x" * (agents.NOTICE_TEXT_LIMIT + 500) + "TAIL"
    _send(db, how, long)
    cut = pushed[2][0]
    assert "TAIL" not in cut
    assert db.read_held("boss") == []   # all marked read: no read_messages call needed
    message_id = int(cut.rsplit("message_id=", 1)[1].split(")")[0])
    assert "TAIL" in agents.full_message(db, "boss", message_id)


def test_a_message_arriving_mid_delivery_is_pushed_once(db, boss, monkeypatch):  # noqa: F811
    """B arrives while A's copy is being handed over: each is pushed, once."""
    (Path(boss.repo_root) / ".brindle").mkdir(exist_ok=True)
    (Path(boss.repo_root) / ".brindle" / "config.json").write_text(json.dumps({"supervisor_notice_text": True}))
    texts = []

    def deliver(db_, agent, message_id, text, sender_id):
        texts.append(text)
        if len(texts) == 1:   # A's hand-over: B arrives now
            agents.send_message(db, "boss", "message B", sender_id="w1")
        db.mark_delivered(message_id)
        return True

    monkeypatch.setattr(agents, "_deliver_to_inbox", deliver)
    agents.send_message(db, "boss", "message A", sender_id="w1")
    assert [sum(f"message {x}\n" in t for t in texts) for x in "AB"] == [1, 1]
    assert db.read_held("boss") == []   # nothing left for a pull, nor read twice
