"""A model the person names in the app (the sentence rules are in test_routing)."""
import asyncio

from brindle import agents, mcp_server
from brindle.daemon.routes_actions import message_agent
from test_routing import boss  # noqa: F401 - fixture: a supervisor in this repo


def test_named_model_in_a_busy_session(db, repo, boss, monkeypatch):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    asked = "use fable"

    def assign():
        return asyncio.run(mcp_server.assign("dev.claude-fable", "do A", asked=asked, dry_run=True))

    assert message_agent(db, {"id": "boss"}, {"text": asked}) == {"status": "queued"}
    assert "leave agent_profile out" in assign()
    assert message_agent(db, {"id": "boss"}, {"text": asked, "typed": True}) == {"status": "queued"}
    assert assign().startswith("Dry run")
