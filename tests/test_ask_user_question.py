"""Claude's question dialog does not need a brindle permission decision."""

import time

import pytest

from brindle import agents, permissions, tmux
from brindle.config import set_local
from brindle.daemon.holds import Holder
from brindle.db import Agent
from brindle.service import inbox
from workspace_template import copy_workspace, workspace_template  # noqa: F401 (a fixture)

QUESTION = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "Which option?"}]}}


@pytest.fixture
def supervisor(db, workspace_template, tmp_path):
    ws = copy_workspace(workspace_template, db, tmp_path)
    a = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%boss", None,
              time.time())
    db.add_agent(a)
    return ws, a


@pytest.mark.parametrize("policy_on", [
    pytest.param(False, marks=pytest.mark.variant("the reported bug: with no policy, a question became an Inbox permission card")),
    pytest.param(True, marks=pytest.mark.variant("a matching policy ask must also leave the question to Claude")),
])
def test_ask_user_question_does_not_create_a_permission_request(db, supervisor, monkeypatch, policy_on):
    ws, a = supervisor
    monkeypatch.setattr(Holder, "register", lambda *args, **kwargs: False)
    monkeypatch.setattr("brindle.permission_routing.tell_waiting_on_person", lambda *args: None)
    if policy_on:
        set_local(ws.repo_root, "permission_policy", "on")
        permissions.add_rule("other", "AskUserQuestion", "ask")

    assert agents.handle_hook(db, a.id, "permission-request", QUESTION) is None
    assert not db.permission_requests_of(a.id)
    assert db.conn.execute("SELECT 1 FROM permission_asks WHERE agent_id=?", (a.id,)).fetchone() is None
    assert db.get_agent(a.id).status == "waiting"


@pytest.mark.variant("skipping the permission card must not bypass a policy that denies questions")
def test_ask_user_question_respects_a_policy_deny(db, supervisor):
    ws, a = supervisor
    set_local(ws.repo_root, "permission_policy", "on")
    permissions.add_rule("other", "AskUserQuestion", "deny")

    answer = agents.handle_hook(db, a.id, "permission-request", QUESTION)
    assert answer and answer["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert not db.permission_requests_of(a.id)
    assert db.conn.execute("SELECT asked FROM permission_asks WHERE agent_id=?", (a.id,)).fetchone()["asked"] == 0
    assert db.get_agent(a.id).status == "processing"


@pytest.mark.parametrize("screen", [
    pytest.param("Do you want to proceed?\n\n ❯ 1. Proceed\n   2. Review first\n   3. Type something.\n"
     "\n   4. Chat about this\n\n Enter to select · ↑/↓ to navigate · Esc to cancel\n",
                 marks=pytest.mark.variant("the question menu's footer reads like a tool approval; the pane must still show as waiting")),
    pytest.param("Review your answers\n\n Do you want to proceed?\n → Proceed\n\n"
                 " ❯ 1. Submit answers\n   2. Cancel\n",
                 marks=pytest.mark.variant("the answer review screen has confirmation buttons and no navigation footer")),
])
def test_ask_user_question_pane_surfaces_as_waiting(db, supervisor, monkeypatch, screen):
    ws, a = supervisor
    db.set_status(a.id, "waiting")
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: screen)
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": "waiting"}]}]
    cards = inbox.items(db, ws.repo_root, snapshot_rows=snapshot)
    assert [card.kind for card in cards if card.agent_id == a.id] == ["waiting"]
