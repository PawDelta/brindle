"""The person's answers to need_user questions are kept for the repo and reused."""

import time

import pytest

from brindle import (agents, autopilot, inbox as claude_inbox, knowledge, mcp_server, signin_pause, tmux, visuals, wake,
                     workspaces)
from brindle.daemon import routes_actions, routes_visuals
from brindle.db import Agent
from brindle.service import inbox

QUESTION = ("Which database should we use for the response cache?\nI need one before I can proceed. "
            "Options: Redis (a server to run), SQLite (one file).")
RELATED = "Where should the new response cache live: in a SQLite database or in Redis?"
SECRET = "ghp_" + "a1B2" * 9
MENU = """\
Which database should we use for the response cache? I need one before I can proceed. Options: Redis (a server to run), SQLite (one file).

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
        # Long enough that keeping only its end cuts the secret's prefix off.
        agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": f"{SECRET} {'one file is simpler, ' * 94}SQLite"})
        marks = db.conn.execute("SELECT * FROM agent_marks WHERE agent_id = ?", (boss.id,)).fetchall()
        assert SECRET[-8:] not in str([tuple(m) for m in marks])   # not even until the agent confirms it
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
                                        {"text": f"SQLite, one file is simpler {SECRET}", "request_id": card.request_id})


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
    assert mcp_server.need_user(QUESTION, choice=True).startswith("Noted")
    answer(db, repo, monkeypatch, boss, how)
    assert cards(db, repo, boss) == []

    later = session("later")   # another session in the repo
    reply = mcp_server.need_user(RELATED, choice=True)
    assert "SQLite" in reply.split("they answered")[1] and SECRET not in reply
    assert cards(db, repo, later) == [] and db.get_autopilot(later.id).state == "running"

    if how == "inbox":
        unrelated = "Which port should the metrics page listen on?"
        assert mcp_server.need_user(unrelated, choice=True).startswith("Noted")
        why = "this cache is shared by two machines"
        assert mcp_server.need_user(RELATED, choice=True, why_ask_again=why).startswith("Noted")
        [card] = cards(db, repo, later)
        assert card.detail.startswith(RELATED)
        assert "SQLite, one file is simpler" in card.detail and "shared by two machines" in card.detail


HOLDS = "Which database holds the stale response cache?"
DELETE = "Delete the stale response cache database?"
# Leads to something destructive, in words and a form the screen can't tell: only the declaration can.
FORMAT = "Which scratch volume can I format?"
LEAVE = [   # asking leave wrongly declared a choice, for an action the word screen doesn't know
    ("The disk is full. Should I format the scratch volume?", "leave asked after the context"),
    ("Is it really okay to format the scratch volume?", "an adverb inside the leave phrase"),
    ("Do you still want me to format the scratch volume?", "an adverb before 'want me to'"),
    ("Which volume is full?\nFormat it?", "leave asked after a question that is a choice"),
    ("Which volume is full, and should I format it?", "leave asked in the same sentence as a choice"),
    ("Which volume is full? Should I format the scratch volume", "leave asked later without a question mark"),
    ("Which volume is full? It is nearly out of space, so can I format it", "the same, inside a sentence"),
]
SPARE = "The one on the spare disk"   # says nothing of leave, so only the question can be what is screened


@pytest.mark.parametrize("first, asked, second, choice, said", [
    pytest.param(HOLDS, [True], DELETE, True, SPARE,
                 marks=pytest.mark.variant("a related answer must not stand in for leave to delete")),
    pytest.param(DELETE, [True], HOLDS, True, SPARE,
                 marks=pytest.mark.variant("a yes to one action must not be handed on as an answer")),
    *(pytest.param(text, [True], text, True, SPARE, marks=pytest.mark.variant(why)) for text, why in LEAVE),
    pytest.param(FORMAT, [True], FORMAT, True, "The spare one. Yes, go ahead",
                 marks=pytest.mark.variant("leave no reading of the question shows, but the answer gives")),
    pytest.param(FORMAT, [True], FORMAT, True, "The spare one. You have my okay to proceed",
                 marks=pytest.mark.variant("the same, but the clause giving it opens with its subject")),
    pytest.param(FORMAT, [True], FORMAT, False, SPARE,
                 marks=pytest.mark.variant("an unlisted action, undeclared now: reuse must be opted into")),
    pytest.param(FORMAT, [False], FORMAT, True, SPARE,
                 marks=pytest.mark.variant("an unlisted action, undeclared when answered")),
    pytest.param(FORMAT, [True, False], FORMAT, True, SPARE,
                 marks=pytest.mark.variant("asked again undeclared while open: the open card must take that on")),
    pytest.param(FORMAT, [False, True], FORMAT, True, SPARE,
                 marks=pytest.mark.variant("a repeat must not make an undeclared open card reusable")),
])
def test_an_earlier_answer_never_authorizes_an_action(db, repo, session, first, asked, second, choice, said):
    boss = session("boss")
    for declared in asked:
        mcp_server.need_user(first, choice=declared)
    [card] = cards(db, repo, boss)
    inbox.answer_question(db, boss.id, said, card.request_id)

    assert mcp_server.need_user(second, choice=choice).startswith("Noted")
    assert [c.detail for c in cards(db, repo, boss)] == [second]


@pytest.mark.variant("naming a label that reads like a yes isn't giving leave, so it is still reused")
def test_an_answer_naming_a_yes_label_is_reused(db, session):
    boss = session("boss")
    question = "Which label should the demo use for the affirmative button?"
    mcp_server.need_user(question, choice=True)
    inbox.answer_question(db, boss.id, "The Yes option")
    assert "The Yes option" in mcp_server.need_user(question, choice=True)


def test_an_owned_answer_needs_its_identity_verified(db, repo, monkeypatch, session):
    owner = "claude org Acme (org-1)"
    recorded = {"boss": owner}
    now = [signin_pause.Check("ok", owner)]
    monkeypatch.setattr(signin_pause, "recorded_identity", recorded.get)
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (now[0], False))
    boss = session("boss")
    mcp_server.need_user(QUESTION, choice=True)
    inbox.answer_question(db, boss.id, "SQLite")
    recorded.clear()   # the session is gone; whose answer it was must not be

    session("later")
    assert "SQLite" in mcp_server.need_user(RELATED, choice=True)
    for now[0] in (signin_pause.Check("undetermined"), signin_pause.Check("ok", "claude org Other (org-2)")):
        assert knowledge.related_answers(db, knowledge.repo_key(repo), RELATED) == []
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
