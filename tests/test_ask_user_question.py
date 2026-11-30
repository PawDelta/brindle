"""Claude's question dialog does not need a brindle permission decision."""

import time

from brindle import agents, permissions
from brindle.config import set_local
from brindle.daemon.holds import Holder
from brindle.db import Agent
from workspace_template import copy_workspace, workspace_template  # noqa: F401 (a fixture)


def test_ask_user_question_does_not_create_a_permission_request(db, workspace_template, tmp_path, monkeypatch):
    ws = copy_workspace(workspace_template, db, tmp_path)
    a = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%boss", None,
              time.time())
    db.add_agent(a)
    monkeypatch.setattr(Holder, "register", lambda *args, **kwargs: False)
    monkeypatch.setattr("brindle.permission_routing.tell_waiting_on_person", lambda *args: None)
    payload = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "Which option?"}]}}

    assert agents.handle_hook(db, a.id, "permission-request", payload) is None
    assert not db.permission_requests_of(a.id)
    assert db.conn.execute("SELECT 1 FROM permission_asks WHERE agent_id=?", (a.id,)).fetchone() is None

    set_local(ws.repo_root, "permission_policy", "on")
    permissions.add_rule("other", "AskUserQuestion", "ask")
    assert agents.handle_hook(db, a.id, "pre-tool", payload) is None
