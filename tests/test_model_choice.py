"""A model the person names in the app (the sentence rules are in test_routing)."""
import asyncio

import pytest

from brindle import agents, config, mcp_server, tmux
from brindle import visual_offers as offers
from brindle.daemon.routes_actions import chat_enqueue, chat_send, message_agent
from test_routing import boss  # noqa: F401 - fixture: a supervisor in this repo


@pytest.mark.parametrize("send", [
    message_agent,   # the Inbox answer box and the drawn view
    pytest.param(chat_enqueue, marks=pytest.mark.variant("the message box's busy route is its own path")),
])
def test_named_model_in_a_busy_session(db, repo, boss, monkeypatch, send):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    asked = "use fable"

    def assign():
        return asyncio.run(mcp_server.assign("dev.claude-fable", "do A", asked=asked, dry_run=True))

    assert send(db, {"id": "boss"}, {"text": asked})["status"] == "queued"
    assert "leave agent_profile out" in assign()
    assert send(db, {"id": "boss"}, {"text": asked, "typed": True})["status"] == "queued"
    assert assign().startswith("Dry run")


def test_message_box_words_count_at_the_paste(db, repo, boss, monkeypatch):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    db.update_agent("boss", status="idle")
    seen = []

    def paste(*args, **kwargs):      # the supervisor can act on it from here
        seen.append(asyncio.run(mcp_server.assign("dev.claude-fable", "do A", asked="use fable", dry_run=True)))

    monkeypatch.setattr(tmux, "paste", paste)
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)
    chat_send(db, {"id": "boss"}, {"text": "use fable", "typed": True})
    assert seen[0].startswith("Dry run")


def test_queued_draft_answers_no_visual_offer(db, repo, boss, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    config.set_user("visuals", "on")
    offered = offers.offer(db, db.get_agent("boss"), "Which layout?", "layout")["id"]
    chat_enqueue(db, {"id": "boss"}, {"text": "use fable", "typed": True})
    assert offers.current(db, "boss")["id"] == offered
