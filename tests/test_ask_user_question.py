"""Claude's question dialog does not need a brindle permission decision."""

import json
import time

import pytest

from brindle import agents, company_identity, company_login, identity_lock, permission_asks, permissions, signin_pause, tmux
from brindle.config import set_local
from brindle.daemon.holds import Holder
from brindle.db import Agent
from brindle.service import inbox
from workspace_template import copy_workspace, workspace_template  # noqa: F401 (a fixture)

_REAL_CHECK = signin_pause.check    # before conftest's autouse stub replaces it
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
    data = permission_asks.report(db, repo_root=ws.repo_root)
    assert (data["decisions"], data["asks"]) == (1, 0)
    assert db.get_agent(a.id).status == "processing"


@pytest.mark.parametrize("screen, kind", [
    pytest.param("Do you want to proceed?\n\n ❯ 1. Proceed\n   2. Review first\n   3. Type something.\n"
     "\n   4. Chat about this\n\n Enter to select · ↑/↓ to navigate · Esc to cancel\n", "question",
                 marks=pytest.mark.variant("the question menu's footer reads like a tool approval; the pane must still reach the person")),
    pytest.param("Review your answers\n\n Do you want to proceed?\n → Proceed\n\n"
                 " ❯ 1. Submit answers\n   2. Cancel\n", "waiting",
                 marks=pytest.mark.variant("the answer review screen has confirmation buttons and no navigation footer")),
])
def test_ask_user_question_pane_surfaces_as_waiting(db, supervisor, monkeypatch, screen, kind):
    ws, a = supervisor
    db.set_status(a.id, "waiting")
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: screen)
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": "waiting"}]}]
    cards = inbox.items(db, ws.repo_root, snapshot_rows=snapshot)
    assert [card.kind for card in cards if card.agent_id == a.id] == [kind]


# Claude Code's AskUserQuestion menu as its pane shows it: a header tab, the
# question, numbered choices with descriptions, and its own two extra entries.
MENU = """\
⏺ I need to pick a cache backend before going on.

────────────────────────────────────────────────────────────
 ☐ Cache

Which database should the cache use?

❯ 1. Redis
     Fast, needs a server
  2. SQLite
     Local file, no server
  3. Type something.
────────────────────────────────────────────────────────────
  4. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""


@pytest.mark.parametrize("answer, keys, pasted", [
    ({"choice": "2"}, ("2",), []),
    ({"text": "Postgres"}, ("3",), ["Postgres"]),   # the person's own words go in Claude's "Type something." entry
])
def test_question_menu_becomes_choices_and_a_choice_sends_its_number(db, supervisor, monkeypatch, answer, keys, pasted):
    ws, a = supervisor
    db.set_status(a.id, "waiting")
    screen = [MENU]
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: screen[0])
    sent, typed = [], []
    monkeypatch.setattr(tmux, "send_keys", lambda target, *keys, **kwargs: sent.append((target, keys)))
    monkeypatch.setattr(tmux, "paste", lambda target, text, **kwargs: typed.append(text))
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": "waiting"}]}]

    [card] = [card for card in inbox.items(db, ws.repo_root, snapshot_rows=snapshot) if card.agent_id == a.id]
    assert (card.kind, card.detail) == ("question", "Which database should the cache use?")
    assert [(c.id, c.label) for c in card.choices] == [("1", "Redis"), ("2", "SQLite")]

    # A stale card: the pane now asks another question with the very same choices.
    screen[0] = MENU.replace("Which database should the cache use?", "Which database should the queue use?")
    with pytest.raises(inbox.ServiceError):
        inbox.choose_answer(db, a.id, card.request_id, **answer)
    assert sent == []
    screen[0] = MENU
    inbox.choose_answer(db, a.id, card.request_id, **answer)
    assert (sent, typed) == ([("%boss", keys)], pasted)
    assert db.get_agent(a.id).status == "processing"


def _status(org: str, name: str) -> tuple[int, str]:
    return 0, json.dumps({"loggedIn": True, "orgId": org, "orgName": name})


@pytest.mark.parametrize("after", [
    pytest.param(_status("org-b", "Other"), marks=pytest.mark.variant("another org signs in within the probe cache's window")),
    pytest.param((124, ""), marks=pytest.mark.variant("a probe that can't tell, midway through a switch, must not let the paste in")),
])
def test_question_menu_other_answer_stops_when_the_identity_changes_between_writes(db, supervisor, monkeypatch, after):
    ws, a = supervisor
    db.set_status(a.id, "waiting")
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: MENU)
    writes = []

    def fake_tmux(*args, authorize=None, **kwargs):
        if args[0] != "delete-buffer":   # paste's own cleanup writes nothing into the pane
            if authorize is not None:
                authorize()
            writes.append(args)

    monkeypatch.setattr(tmux, "_tmux", fake_tmux)
    # The real identity check and its probe cache; only `claude auth status` is faked.
    monkeypatch.setattr(company_identity, "_cache", {})
    monkeypatch.setattr(company_identity, "_setup", lambda: None)
    monkeypatch.setenv("BRINDLE_CLAUDE_BIN", "/fake/claude")
    monkeypatch.setattr(company_login, "which", lambda name: "/fake/claude")
    monkeypatch.setattr(company_login, "run_cmd", lambda argv, *args, **kwargs: after if writes else _status("org-a", "Acme"))
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda agent_id: "claude org Acme (org-a)")
    monkeypatch.setattr(signin_pause, "check", _REAL_CHECK)   # conftest's no_signin_pause stubs it
    assert identity_lock.locked_by(a.id) is None     # primes the cache with the owner's sign-in
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": "waiting"}]}]
    [card] = [card for card in inbox.items(db, ws.repo_root, snapshot_rows=snapshot) if card.agent_id == a.id]

    # The switch comes once the custom entry's number key went in: the paste never does.
    with pytest.raises(agents.AgentError):
        inbox.choose_answer(db, a.id, card.request_id, text="Postgres")
    assert writes == [("send-keys", "-t", "%boss", "3")]
