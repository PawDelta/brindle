"""A model the person names in the app (the sentence rules are in test_routing)."""
import asyncio

import pytest

from brindle import agents, mcp_server
from brindle.daemon.routes_actions import chat_enqueue, message_agent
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
