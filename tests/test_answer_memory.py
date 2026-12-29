"""The person's answers to need_user questions are kept for the repo and reused."""

import time

import pytest

from brindle import agents, autopilot, inbox as claude_inbox, knowledge, mcp_server, tmux, visuals, wake, workspaces
from brindle.daemon import routes_actions, routes_visuals
from brindle.db import Agent
from brindle.service import inbox

QUESTION = "Which database should the response cache use?\nOptions: Redis (a server to run), SQLite (one file)."
RELATED = "Should the new response cache live in a SQLite database or in Redis?"
MENU = """\
Which database should the response cache use? Options: Redis (a server to run), SQLite (one file).

❯ 1. Redis
  2. SQLite
  3. Type something.

Enter to select · ↑/↓ to navigate · Esc to cancel
"""


@pytest.fixture
def session(db, repo, monkeypatch):
    """``session(id)``: a supervisor of its own in the repo, now the one calling the tools."""
    monkeypatch.setattr(tmux, "window_alive", lambda *args, **kwargs: True)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(claude_inbox, "usable", lambda agent: True)
    monkeypatch.setattr(claude_inbox, "send", lambda recipient, text, *, sender: True)

    def start(agent_id: str) -> Agent:
        ws = workspaces.create(db, str(repo), f"feat/{agent_id}").workspace
        agent = Agent(agent_id, ws.id, "supervisor", "claude", None, "interactive", "idle", f"%{agent_id}", None,
                      time.time())
        db.add_agent(agent)
        db.add_autopilot(agent_id)
        monkeypatch.setenv("BRINDLE_AGENT_ID", agent_id)
        return agent
    return start


def cards(db, repo, agent: Agent) -> list:
    return [i for i in inbox.items(db, str(repo), panes={agent.tmux_window: True})
            if i.agent_id == agent.id and i.kind in ("question", "visual")]


def answer(db, repo, monkeypatch, boss: Agent, how: str) -> None:
    """The person answers boss's open question with SQLite."""
    if how == "chat":
        agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "SQLite, one file is simpler"})
        mcp_server.need_user(answered=True)
    elif how == "terminal":
        mcp_server.need_user(answered=True, answer="SQLite, one file is simpler")
    elif how == "menu":
        db.set_status(boss.id, "waiting")
        monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: MENU)
        monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: None)
        [card] = cards(db, repo, boss)
        routes_actions.inbox_action(db, {"id": boss.id, "action": "choose"}, {"token": card.request_id, "choice": "2"})
        monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: "")
    else:
        [card] = cards(db, repo, boss)
        if how == "native":   # its runner takes the delivered answer in before the Inbox settles the question
            send = agents.send_answer
            monkeypatch.setattr(agents, "send_answer", lambda db_, root, text, *a, **kw: (
                autopilot.user_spoke(db_, boss, text), send(db_, root, text, *a, **kw))[1])
        if how == "visual":
            monkeypatch.setenv("BRINDLE_VISUALS", "1")
            monkeypatch.setattr("brindle.visual_offers.consume", lambda *args: None)
            shown = visuals.publish(db, boss, "Cache", "<p>Choose.</p>", "Pick a backend",
                                    [{"id": "a", "label": "Redis"}, {"id": "b", "label": "SQLite"}],
                                    question_ref=f"{boss.id}:{card.request_id}")
            routes_visuals.answer(db, {"id": shown["id"]}, {"rev": shown["rev"], "option": "b"})
        else:
            routes_actions.inbox_action(db, {"id": boss.id, "action": "answer"},
                                        {"text": "SQLite, one file is simpler", "request_id": card.request_id})


@pytest.mark.parametrize("how", [
    "inbox",
    pytest.param("menu", marks=pytest.mark.variant("a choice is a key press: its label must be what is kept")),
    pytest.param("visual", marks=pytest.mark.variant("a visual's answer is an option id: its label must be kept")),
    pytest.param("chat", marks=pytest.mark.variant("a chat reply releases the question before the agent confirms it")),
    pytest.param("terminal", marks=pytest.mark.variant("brindle never sees the words, only the agent's report")),
    pytest.param("native", marks=pytest.mark.variant("the runner releases the question before the Inbox settles it")),
])
def test_a_related_question_gets_the_earlier_answer_and_raises_no_card(db, repo, monkeypatch, session, how):
    boss = session("boss")
    assert mcp_server.need_user(QUESTION).startswith("Noted")
    answer(db, repo, monkeypatch, boss, how)
    assert cards(db, repo, boss) == []

    later = session("later")   # another session in the repo
    reply = mcp_server.need_user(RELATED)
    assert "SQLite" in reply.split("they answered")[1]
    assert cards(db, repo, later) == [] and db.get_autopilot(later.id).state == "running"

    if how == "inbox":
        assert mcp_server.need_user("Which port should the metrics page listen on?").startswith("Noted")   # unrelated
        assert mcp_server.need_user(RELATED, why_ask_again="this cache is shared by two machines").startswith("Noted")
        [card] = cards(db, repo, later)
        assert card.detail.startswith(RELATED)
        assert "SQLite, one file is simpler" in card.detail and "shared by two machines" in card.detail


@pytest.mark.parametrize("first, declared, second, asks_leave", [
    ("Which database holds the stale response cache?", False, "Delete the stale response cache database?", False),
    pytest.param("Delete the stale response cache database?", False, "Which database holds the stale response cache?",
                 False, marks=pytest.mark.variant("a yes to one action must not be handed on as an answer")),
    pytest.param("Is the stale response cache database finished with?", True,
                 "Is the stale response cache database finished with?", False,
                 marks=pytest.mark.variant("leave whose wording brindle can't tell, declared when first asked")),
    pytest.param("Is the stale response cache database finished with?", False,
                 "Is the stale response cache database finished with?", True,
                 marks=pytest.mark.variant("leave whose wording brindle can't tell, declared when asked again")),
])
def test_an_earlier_answer_never_authorizes_an_action(db, repo, session, first, declared, second, asks_leave):
    boss = session("boss")
    mcp_server.need_user(first, approval=declared)
    [card] = cards(db, repo, boss)
    inbox.answer_question(db, boss.id, "Yes", card.request_id)

    assert mcp_server.need_user(second, approval=asks_leave).startswith("Noted")
    assert [c.detail for c in cards(db, repo, boss)] == [second]


def test_a_secret_in_an_answer_is_not_kept(db, repo, session):
    boss = session("boss")
    mcp_server.need_user(QUESTION)
    secret = "ghp_" + "a1B2" * 9
    inbox.answer_question(db, boss.id, f"SQLite, and here is {secret}")
    [kept] = knowledge.related_answers(db, knowledge.repo_key(repo), QUESTION)
    assert "SQLite" in kept["answer"] and secret not in kept["answer"]
