import time

from brindle import agents, quota, tmux, workspaces
from brindle.db import Agent


REAL_PULLS = agents.pulls_messages  # conftest disables pull delivery


def test_codex_arrival_and_turn_end_share_one_notice(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    db.add_agent(Agent("boss", ws.id, "supervisor", "codex", None, "interactive", "idle",
                       "@0", None, now))
    monkeypatch.setattr(agents, "pulls_messages", REAL_PULLS)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    monkeypatch.setattr(quota, "refresh_codex", lambda: False)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: "")
    pasted = []
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))

    def turn_end():
        agents.handle_hook(db, "boss", "codex-notify", {"type": "agent-turn-complete"})

    agents.send_message(db, "boss", "Report", sender_id="worker")
    assert len(pasted) == 1
    turn_end()
    assert len(pasted) == 1

    now += db.NOTICE_TTL + 1
    turn_end()
    assert len(pasted) == 2
    agents.send_message(db, "boss", "Needs a decision", sender_id="worker")
    turn_end()
    assert len(pasted) == 2
    db.add_agent(Agent("peer", ws.id, "supervisor", "codex", None, "interactive", "idle",
                       "@1", None, now))
    agents.send_message(db, "boss", "Handing off the branch", sender_id="peer")
    assert len(pasted) == 3 and "Handing off the branch" in pasted[-1]
    assert [m.body for m in db.read_held("boss")] == ["Report", "Needs a decision"]

    turn_end()
    # Reports are stored before their separate handover.
    db.enqueue_held("boss", "New batch", "worker")
    agents._notify_supervisor(db, db.get_agent("boss"))
    assert len(pasted) == 4
    turn_end()
    assert len(pasted) == 4
    db.read_held("boss")

    # The sender exited after claiming, before queuing. Even a delivered
    # notice from the previous batch at the same instant cannot cover this one.
    lost = db.enqueue_held("boss", "Still waiting", "worker")
    assert db.claim_notice("boss")
    turn_end()
    assert len(pasted) == 5
    turn_end()
    assert len(pasted) == 5
    assert [m.id for m in db.read_held("boss")] == [lost]
