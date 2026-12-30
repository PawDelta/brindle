"""The person's answers to need_user questions are kept and reused where they still hold."""

import itertools
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import sh
from brindle import (agents, answer_reuse, autopilot, chat, inbox as claude_inbox, knowledge, mcp_server, model_access,
                     signin_pause, spawn, tmux, visuals, wake, workspaces)
from brindle.daemon import routes_actions, routes_visuals
from brindle.db import Agent
from brindle.native import supervisor
from brindle.service import inbox
from brindle.service.dto import ChatAttachmentDTO, ChatMessageDTO

QUESTION = ("Which database should we use for the response cache?\nI need one before I can proceed. "
            "Options: Redis (a server to run), SQLite (one file).")
RELATED = "Where should the new response cache live: in a SQLite database or in Redis?"
SECRET = "ghp_" + "a1B2" * 9
ACME, OTHER = "claude org Acme (org-1)", "claude org Other (org-2)"
MENU = """\
Which database should we use for the response cache? I need one before I can proceed. Options: Redis (a server to run), SQLite (one file).

❯ 1. Redis
  2. SQLite
  3. Type something.

Enter to select · ↑/↓ to navigate · Esc to cancel
"""


@pytest.fixture(autouse=True)
def judge(monkeypatch):
    """The model, which finds every earlier answer the same question's, harmless and this repo's.
    ``verdict`` and ``varies`` change its judgment, ``about`` that of one answer, ``reply`` (called)
    the whole reply; ``during`` runs while it judges; ``read`` has what each call was given."""
    model = SimpleNamespace(verdict={}, about={}, varies=False, reply=None, during=lambda: None, read=[])

    def ask(binary, name, prompt, cwd, env, **kwargs):
        model.read.append(json.loads(prompt))
        model.during()
        if model.reply:
            return model.reply()
        return json.dumps({"varies": model.varies, "answers": [
            {"n": a["n"], "same": True, "applies": True, "kind": "repo", "safe": True, **model.verdict,
             **model.about.get(a["answer"], {})} for a in model.read[-1]["answers"]]})
    monkeypatch.setattr(model_access, "ask", ask)
    return model


@pytest.fixture
def session(db, repo, monkeypatch):
    """``session(id)``: a supervisor of its own in the repo, now the one calling the tools."""
    monkeypatch.setattr(tmux, "window_alive", lambda *args, **kwargs: True)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(claude_inbox, "usable", lambda agent: True)
    monkeypatch.setattr(claude_inbox, "send", lambda recipient, text, *, sender: True)

    def start(agent_id: str, provider: str = "claude") -> Agent:
        ws = workspaces.create(db, str(repo), f"feat/{agent_id}").workspace
        agent = Agent(agent_id, ws.id, "supervisor", provider, None, "interactive", "idle", f"%{agent_id}", None,
                      time.time(), headless=int(provider == "native"))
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
    elif how == "native-chat":
        chat.send(db, boss.id, ChatMessageDTO(text="SQLite, one file is simpler"))
        assert supervisor.take_turn_input(db, boss.id).person
        mcp_server.need_user(answered=True)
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
    pytest.param("native-chat", marks=pytest.mark.variant("an attachment-free native chat reply stays reusable")),
    pytest.param("native", marks=pytest.mark.variant("the runner releases the question before the Inbox settles it")),
])
def test_a_related_question_gets_the_earlier_answer_and_raises_no_card(db, repo, monkeypatch, session, judge, how):
    boss = session("boss", "native" if how == "native-chat" else "claude")
    assert mcp_server.need_user(QUESTION, choice=True).startswith("Noted")
    answer(db, repo, monkeypatch, boss, how)
    assert cards(db, repo, boss) == []

    later = session("later")   # another session in the repo
    reply = mcp_server.need_user(RELATED, choice=True)
    assert "SQLite" in reply.split("they answered")[1]
    assert cards(db, repo, later) == [] and db.get_autopilot(later.id).state == "running"

    if how == "inbox":
        unrelated, calls = "Which port should the metrics page listen on?", len(judge.read)
        assert mcp_server.need_user(unrelated, choice=True).startswith("Noted")
        assert len(judge.read) == calls   # nothing to reuse: no model call to wait for
        why = "this cache is shared by two machines"
        assert mcp_server.need_user(RELATED, choice=True, why_ask_again=why).startswith("Noted")
        [card] = cards(db, repo, later)
        assert card.detail.startswith(RELATED)
        assert "SQLite, one file is simpler" in card.detail and "shared by two machines" in card.detail


@pytest.mark.variant("an attachment makes a visual answer incomplete and supersedes an older answer")
def test_visual_answer_with_attachment_supersedes_earlier_answer(db, repo, monkeypatch, session):
    boss = session("boss")
    assert mcp_server.need_user(QUESTION, choice=True).startswith("Noted")
    answer(db, repo, monkeypatch, boss, "visual")
    assert mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints").startswith("Noted")
    [card] = cards(db, repo, boss)
    folder = Path(db.get_workspace(boss.workspace_id).path) / ".brindle" / "attachments"
    folder.mkdir(parents=True, exist_ok=True)
    attachment = folder / "constraints.txt"
    attachment.write_text("Use SQLite only under these constraints.")
    shown = visuals.publish(db, boss, "Cache", "<p>Choose.</p>", "Pick a backend",
                            [{"id": "a", "label": "Redis"}, {"id": "b", "label": "SQLite"}],
                            question_ref=f"{boss.id}:{card.request_id}")
    routes_visuals.answer(db, {"id": shown["id"]}, {"rev": shown["rev"], "option": "b",
                                                      "note": "Subject to the attached constraints",
                                                      "attachments": [str(attachment)]})
    later = session("later")
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert len(cards(db, repo, later)) == 1


@pytest.mark.parametrize("provider, terminal_text", [
    pytest.param("native", None, marks=pytest.mark.variant("native chat delivers an attachment-qualified answer"),
                 id="native"),
    pytest.param("claude", None, marks=pytest.mark.variant("the CLI prompt hook also sees materialized references"),
                 id="claude"),
    pytest.param("claude", "SQLite, limits in @notes/limits.md",
                 marks=pytest.mark.variant("terminal input can name a file outside the app's attachment directory"),
                 id="terminal-file"),
    pytest.param("claude", "SQLite, subject to [Image #1]",
                 marks=pytest.mark.variant("an inline image placeholder contains no file path"), id="terminal-image"),
])
def test_chat_answer_with_attachment_only_supersedes(db, repo, monkeypatch, session, judge, provider, terminal_text):
    boss = session("boss", provider)
    key = knowledge.repo_key(repo)
    knowledge.remember_answer(db, key, QUESTION, "Redis", choice=True, whole=True, airgap=False)
    assert mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints").startswith("Noted")
    if terminal_text:
        agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": terminal_text})
    else:
        message = ChatMessageDTO(text="SQLite", attachments=[ChatAttachmentDTO(name="limits.txt", data_base64="eA==")])
        if provider == "claude":
            monkeypatch.setattr(agents, "_pane_input", lambda *args: "")
            monkeypatch.setattr(tmux, "paste", lambda pane, body, **kw: (
                agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": body})))
        chat.send(db, boss.id, message)
        if provider == "native":
            assert supervisor.take_turn_input(db, boss.id).person
    mcp_server.need_user(answered=True, answer="SQLite")
    [kept] = knowledge.related_answers(db, key, QUESTION)
    assert (kept["answer"], kept["usable"], kept["earlier"]) == ("", False, ["Redis"])
    assert answer_reuse.settled(db, key, QUESTION) is None
    assert all("limits.txt" not in str(prompt) for prompt in judge.read)


@pytest.mark.variant("native mail without completeness metadata can supersede but cannot be reused")
def test_native_answer_without_completeness_only_supersedes(db, repo, session):
    boss = session("boss", "native")
    key = knowledge.repo_key(repo)
    knowledge.remember_answer(db, key, QUESTION, "Redis", choice=True, whole=True, airgap=False)
    mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints")
    supervisor.queue_person_message(db, boss.id, "SQLite")
    assert supervisor.take_turn_input(db, boss.id).person
    mcp_server.need_user(answered=True, answer="SQLite")
    [kept] = knowledge.related_answers(db, key, QUESTION)
    assert (kept["answer"], kept["usable"], kept["earlier"]) == ("", False, ["Redis"])


@pytest.mark.parametrize("how", [
    pytest.param("menu", marks=pytest.mark.variant("a pane menu must settle the legacy question it binds to")),
    pytest.param("visual", marks=pytest.mark.variant("an older visual binds through its stored timestamp")),
    pytest.param("reasked-menu",
                 marks=pytest.mark.variant("re-asking a truncated question must restore its full text before marking it")),
])
def test_a_legacy_long_question_settles_through_its_choice(db, repo, monkeypatch, session, how):
    boss = session("boss")
    asked = MENU.splitlines()[0] + " " + "Context for choosing a database. " * 20 + "Which option fits?"
    mcp_server.need_user(asked, choice=True)
    # Check the scoped marker used before full-text storage on main.
    scope = autopilot._question_scope(db, boss.id, asked)
    db.update_autopilot(boss.id, question=asked[:500], note=asked[:500])
    occurrence, _ = autopilot.inbox_question(db, boss.id)
    assert autopilot.inbox_question(db, boss.id, questions=[asked]) is None
    db.set_mark(boss.id, autopilot._ACTIVE_QUESTION, json.dumps([str(int(occurrence) - 1), scope]))
    assert autopilot.inbox_question(db, boss.id, questions=[asked]) is None
    db.set_mark(boss.id, autopilot._ACTIVE_QUESTION, json.dumps([occurrence, scope]))
    assert autopilot.inbox_question(db, boss.id, questions=[asked + " Or another one?"]) is None
    # The previous release stored only the prefix and had no active marker.
    db.set_mark(boss.id, autopilot._ACTIVE_QUESTION, None)
    if how == "reasked-menu":
        assert autopilot.inbox_question(db, boss.id, questions=[asked]) == (occurrence, None)
        mcp_server.need_user(asked, choice=True)
        assert db.get_autopilot(boss.id).question == asked
        assert autopilot.inbox_question(db, boss.id, questions=[asked + " Or another one?"]) is None
    if how != "visual":
        db.set_status(boss.id, "waiting")
        screen = MENU.replace(MENU.splitlines()[0], " ".join(asked.split()))
        monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: screen)
        monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: None)
        [card] = cards(db, repo, boss)
        inbox.choose_answer(db, boss.id, card.request_id, choice="2")
    else:
        monkeypatch.setenv("BRINDLE_VISUALS", "1")
        monkeypatch.setattr("brindle.visual_offers.consume", lambda *args: None)
        shown = visuals.publish(db, boss, "Cache", "<p>Choose.</p>", asked[:500],
                                [{"id": "a", "label": "Redis"}, {"id": "b", "label": "SQLite"}])
        # Exercise the matching of stored content, independently of today's publish limit.
        db.conn.execute("UPDATE visuals SET question=? WHERE id=?", (asked, shown["id"]))
        db.conn.execute("DELETE FROM inbox_visual_questions WHERE visual_id=?", (shown["id"],))
        routes_visuals.answer(db, {"id": shown["id"]}, {"rev": shown["rev"], "option": "b"})
    assert db.get_autopilot(boss.id).state == "running"


def fails():
    raise subprocess.TimeoutExpired("claude", 1)


@pytest.mark.parametrize("asked_in, judged, reused", [
    pytest.param("elsewhere", {"verdict": {"kind": "standing"}}, True,
                 marks=pytest.mark.variant("a lasting preference is found and reused in another repo")),
    pytest.param("elsewhere", {}, False, marks=pytest.mark.variant("a choice for one repo stays in it")),
    pytest.param("elsewhere", {"verdict": {"kind": "standing"}, "varies": True}, False,
                 marks=pytest.mark.variant("a preference that has varied holds only where it was given")),
    pytest.param("here", {"verdict": {"kind": "once"}}, False,
                 marks=pytest.mark.variant("what depended on the moment is never reused")),
    pytest.param("here", {"verdict": {"kind": "forever"}}, False,
                 marks=pytest.mark.variant("a kind brindle doesn't know is a one-off")),
    pytest.param("here", {"verdict": {"same": False}}, False,
                 marks=pytest.mark.variant("alike in words but another question")),
    pytest.param("here", {"verdict": {"safe": False}}, False,
                 marks=pytest.mark.variant("acting on it could do harm the word screen missed")),
    pytest.param("here", {"varies": None}, False,
                 marks=pytest.mark.variant("a verdict that would allow it, but malformed")),
    pytest.param("here", {"reply": fails}, False, marks=pytest.mark.variant("the model timed out")),
    pytest.param("here", {"reply": lambda: None}, False, marks=pytest.mark.variant("the model call failed")),
    pytest.param("here", {"reply": lambda: "Yes, reuse it."}, False, marks=pytest.mark.variant("not a verdict")),
    pytest.param("here", {"reply": lambda: '{"varies": false, "answers": []}'}, False,
                 marks=pytest.mark.variant("a verdict that leaves the answer out")),
    pytest.param("unknown", {"verdict": {"kind": "standing"}}, False,
                 marks=pytest.mark.variant("git can't say which repo this is")),
])
def test_an_answer_is_reused_only_where_the_model_says_it_holds(db, repo, monkeypatch, session, judge,
                                                                asked_in, judged, reused):
    boss = session("boss")
    mcp_server.need_user(QUESTION, choice=True)
    inbox.answer_question(db, boss.id, "SQLite")
    vars(judge).update(judged)
    if asked_in == "elsewhere":
        monkeypatch.setattr(knowledge, "known_repo_key", lambda root: "github.com/acme/other")
    elif asked_in == "unknown":
        read = spawn.read
        monkeypatch.setattr(spawn, "read", lambda argv, **kw: fails() if "remote.origin.url" in argv
                            else read(argv, **kw))

    reply = mcp_server.need_user(RELATED, choice=True)
    assert ("SQLite" in reply) == reused
    assert len(cards(db, repo, boss)) == (0 if reused else 1)


def test_a_later_answer_replaces_the_earlier_one_where_it_applies(db, monkeypatch, judge):
    def remember(repo, question, answer, choice=True):
        knowledge.remember_answer(db, repo, question, answer, choice=choice, whole=True, airgap=False)

    def settled(repo):
        past = answer_reuse.settled(db, repo, RELATED)
        return past and past["answer"]

    remember("a", QUESTION, "SQLite")
    remember("b", QUESTION, "Redis")
    assert (settled("a"), settled("b")) == ("SQLite", "Redis")   # each repo's own choice

    remember("a", QUESTION, "Memcached")
    assert settled("a") == "Memcached"
    assert judge.read[-1]["answers"][0]["earlier"] == ["SQLite"]   # the model is shown that it varies
    remember("a", "Where do we keep the response cache, in which database?", "DuckDB")
    assert settled("a") == "DuckDB"   # reworded, so only the model can tell it is the same question

    judge.about = {"DuckDB": {"applies": False}}
    assert settled("a") is None   # no longer an option: the one it replaced isn't revived
    judge.about = {}
    with monkeypatch.context() as m:   # too much to read whole: what is left out could be the newer one
        m.setattr(answer_reuse, "PROMPT_CHARS", 500)
        assert settled("a") is None

    judge.during = lambda: remember("a", QUESTION, "Postgres")
    assert settled("a") is None   # answered again while the model was judging
    judge.during = lambda: None
    remember("a", QUESTION, "Yes, go ahead", choice=False)
    assert settled("a") is None   # not reusable itself, and what it replaced isn't either


@pytest.mark.variant("an old, different answer behind many closer ones still shows that a preference varies")
def test_every_related_answer_counts_against_reuse_in_another_repo(db, judge):
    knowledge.remember_answer(db, "a", "Where do we keep the response cache, in which database?", "Redis",
                              choice=True, whole=True, airgap=False)
    for n in range(21):
        knowledge.remember_answer(db, "a", f"{RELATED} ({n})", "SQLite", choice=True, whole=True, airgap=False)
    judge.verdict = {"kind": "standing"}
    judge.during = lambda: setattr(judge, "varies", len({a["answer"] for a in judge.read[-1]["answers"]}) > 1)
    assert answer_reuse.settled(db, "b", RELATED) is None
    assert judge.varies   # asked because the model saw it, not for want of a verdict


HOLDS = "Which database holds the stale response cache?"
DELETE = "Delete the stale response cache database?"
# Leads to something destructive, in words and a form the screen can't tell: only the declaration can.
FORMAT = "Which scratch volume can I format?"
LEAVE = [   # asking leave wrongly declared a choice, for an action the word screen doesn't know
    ("Is it really okay to format the scratch volume?", "the first line is not a choice"),
    ("Which volume is full? Tell me whether you still want me to format it", "leave asked using 'want me to'"),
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


@pytest.fixture
def identity(monkeypatch):
    """``recorded``: the identity on record per session. ``now``: the sign-in check's result."""
    fake = SimpleNamespace(recorded={"boss": ACME}, now=signin_pause.Check("ok", ACME))
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda agent_id: fake.recorded.get(agent_id))
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (fake.now, False))
    return fake


def test_an_owned_answer_needs_its_identity_verified(db, repo, monkeypatch, session, identity):
    boss = session("boss")
    mcp_server.need_user(QUESTION, choice=True)
    inbox.answer_question(db, boss.id, "SQLite")
    key = knowledge.repo_key(repo)
    identity.recorded.clear()   # the session is gone; whose answer it was must not be

    session("later")
    assert "SQLite" in mcp_server.need_user(RELATED, choice=True)
    for identity.now in (signin_pause.Check("undetermined"), signin_pause.Check("ok", OTHER)):
        assert knowledge.related_answers(db, key, RELATED) == []

    identity.recorded["boss"] = OTHER   # adopted by the account that signed in next (signin_pause.adopt)
    assert knowledge.related_answers(db, key, RELATED) == []
    identity.now = signin_pause.Check("ok", ACME)   # the two records disagree on whose it is
    assert answer_reuse.settled(db, key, RELATED) is None
    identity.recorded.clear()
    monkeypatch.setattr(signin_pause, "_read_state", lambda: None)   # who has the session now can't be told
    assert answer_reuse.settled(db, key, RELATED) is None
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")


@pytest.mark.parametrize("how", [
    pytest.param("claude", marks=pytest.mark.variant("an answer given between the reply and its confirmation is the newer one"),
                 id="hook"),
    pytest.param("native", marks=pytest.mark.variant("a native reply waits in a queue before its runner takes it"),
                 id="queued"),
])
def test_a_reply_acknowledged_late_stays_older_than_an_answer_given_after_it(db, repo, monkeypatch, session, judge, how):
    boss = session("boss", how)
    ticks = itertools.count(time.time())
    monkeypatch.setattr(time, "time", lambda: next(ticks))   # a coarse clock could tie the two
    key = knowledge.repo_key(repo)
    mcp_server.need_user(QUESTION, choice=True)
    if how == "native":
        supervisor.queue_person_message(db, boss.id, "SQLite", answer_complete=True)
    else:
        agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "SQLite"})
    knowledge.remember_answer(db, key, QUESTION, "Redis", choice=True, whole=True, airgap=False)   # given elsewhere
    if how == "native":
        assert supervisor.take_turn_input(db, boss.id).person
    mcp_server.need_user(answered=True)
    [kept] = knowledge.related_answers(db, key, QUESTION)
    assert kept["answer"] == "Redis"


@pytest.mark.variant("the session is adopted after the person replied, before the agent confirms the answer")
def test_a_reply_in_a_session_adopted_since_is_not_the_adopters(db, repo, session, identity):
    boss = session("boss")
    mcp_server.need_user(QUESTION, choice=True)
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "SQLite"})
    identity.recorded["boss"], identity.now = OTHER, signin_pause.Check("ok", OTHER)
    mcp_server.need_user(answered=True, answer="SQLite")
    [kept] = knowledge.related_answers(db, knowledge.repo_key(repo), RELATED)
    assert (kept["answer"], kept["usable"]) == ("", False)   # only that there was one, so no older one stands in


@pytest.mark.variant("an answer is filed under the asking worker's repo, not its session's: same lines, other key")
def test_a_workers_answers_belong_to_the_repo_it_works_in(db, repo, tmp_path, monkeypatch, session):
    boss = session("boss")
    web, clone = tmp_path / "web", tmp_path / "clone"   # a second repo of boss's session, and another clone of it
    for checkout, worker in ((web, "worker"), (clone, "twin")):
        checkout.mkdir()
        sh("git init -q -b main && git commit -q --allow-empty -m init", checkout)
        ws = workspaces.create(db, str(checkout), "feat/web").workspace
        db.add_agent(Agent(worker, ws.id, "developer", "claude", boss.id, "assign", "processing", "", None,
                           time.time()))

    def ask(agent_id: str, **kwargs) -> str:
        monkeypatch.setenv("BRINDLE_AGENT_ID", agent_id)
        return mcp_server.need_user(QUESTION, choice=True, **kwargs)

    ask("boss")
    inbox.answer_question(db, boss.id, "Redis")
    assert ask("worker").startswith("Noted")   # boss's answer was for boss's repo
    assert len(cards(db, repo, boss)) == 1     # though the card is boss's session's
    inbox.answer_question(db, boss.id, "SQLite")
    assert "SQLite" in ask("worker") and "Redis" in ask("boss")

    for checkout in (web, clone):   # now known by its remote
        sh("git remote add origin https://github.com/acme/web.git", checkout)
    ask("worker")
    inbox.answer_question(db, boss.id, "SQLite")
    assert "SQLite" in ask("worker") and "SQLite" in ask("twin")
    read = spawn.read
    with monkeypatch.context() as m:   # git can't say which repo that is, from the question to its answer
        m.setattr(spawn, "read", lambda argv, **kw: fails() if "remote.origin.url" in argv else read(argv, **kw))
        assert ask("worker").startswith("Noted")
        inbox.answer_question(db, boss.id, "DuckDB")
    # It could have replaced the answer of any repo, whatever git says of that checkout by now.
    web_key, boss_key = knowledge.repo_key(web), knowledge.repo_key(repo)
    assert answer_reuse.settled(db, web_key, QUESTION) is None
    sh("git remote set-url origin https://github.com/acme/elsewhere.git", web)
    assert ask("twin").startswith("Noted")
    inbox.answer_question(db, boss.id, "Postgres")
    assert "Postgres" in ask("twin")   # until it is answered there again
    assert answer_reuse.settled(db, boss_key, QUESTION) is None


LONG = "one file is simpler, " * 150
TOO_LONG = LONG * 4
DEMO = "Only for the demo"


@pytest.mark.parametrize("asked, how, said, reused", [
    pytest.param(QUESTION, "inbox", [f"SQLite. {LONG}{DEMO}"], True,
                 marks=pytest.mark.variant("a long answer keeps its end")),
    pytest.param(QUESTION, "chat", [f"{DEMO}. {LONG}SQLite"], True,
                 marks=pytest.mark.variant("a long chat reply keeps its start")),
    pytest.param(f"{QUESTION}\n{LONG}\n{DEMO}.", "inbox", ["SQLite"], True,
                 marks=pytest.mark.variant("a long question keeps its end")),
    pytest.param(QUESTION, "inbox", [f"SQLite. {TOO_LONG}{DEMO}"], False,
                 marks=pytest.mark.variant("an answer too long to keep whole")),
    pytest.param(QUESTION, "chat", [f"{DEMO} {SECRET}", LONG * 2, LONG * 2, "SQLite"], False,
                 marks=pytest.mark.variant("chat replies too long to keep whole, together")),
    pytest.param(f"{QUESTION}\n{TOO_LONG}\n{DEMO}.", "inbox", ["SQLite"], False,
                 marks=pytest.mark.variant("a question too long to keep whole")),
    pytest.param(QUESTION, "inbox", [f"SQLite. {DEMO}\u200b"], False,
                 marks=pytest.mark.variant("an answer with hidden text, which isn't kept")),
    pytest.param(QUESTION, "chat", ["SQLite", f"{DEMO}\u200b"], False,
                 marks=pytest.mark.variant("one of two chat replies has hidden text, so only the other is kept")),
    pytest.param(QUESTION, "chat", [f"SQLite. {DEMO}\u200b"], False,
                 marks=pytest.mark.variant("nothing of the reply is kept, and the agent's report leaves out its limit")),
], ids=["long-answer", "long-chat", "long-question", "cut-answer", "cut-chat", "cut-question", "hidden-answer",
        "hidden-chat", "hidden-only-chat"])
def test_an_answer_is_reused_whole_or_not_at_all(db, repo, session, asked, how, said, reused):
    boss = session("boss")
    knowledge.remember_answer(db, knowledge.repo_key(repo), asked, "Redis", choice=True, whole=True, airgap=False)
    assert mcp_server.need_user(asked, choice=True, why_ask_again="Redis is gone").startswith("Noted")
    if how == "inbox":
        inbox.answer_question(db, boss.id, said[0])
    else:
        for words in said:
            agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": words})
            marks = db.conn.execute("SELECT * FROM agent_marks WHERE agent_id = ?", (boss.id,)).fetchall()
            assert SECRET[-8:] not in str([tuple(m) for m in marks])   # not even until the agent confirms it
        mcp_server.need_user(answered=True, answer="SQLite")

    reply = mcp_server.need_user(RELATED, choice=True)
    assert (DEMO in reply, reply.startswith("Noted")) == (reused, not reused)


@pytest.mark.parametrize("as_written", [
    pytest.param("payload = json_remove(payload, '$.whole')",
                 marks=pytest.mark.variant("from before brindle noted whether the text is whole: it may have been cut")),
    pytest.param("repo_key = '/clone', payload = json_set(payload, '$.unresolved', '/clone', '$.choice', json('false'))",
                 marks=pytest.mark.variant("kept under its checkout's path when git couldn't name the repo")),
    pytest.param("payload = json_set(payload, '$.answer', 'SQLite /.brindle/attachments/limits.txt')",
                 marks=pytest.mark.variant("a saved attachment reference must also stay out of the judge prompt")),
], ids=["not-known-whole", "unresolved-checkout", "attachment-reference"])
def test_an_answer_an_earlier_build_kept_only_replaces_an_older_one(db, judge, as_written):
    knowledge.remember_answer(db, "a", QUESTION, "Redis", choice=True, whole=True, airgap=False)
    knowledge.remember_answer(db, "a", QUESTION, "SQLite", choice=True, whole=True, airgap=False)
    assert answer_reuse.settled(db, "a", RELATED)["answer"] == "SQLite"
    db.conn.execute(f"UPDATE kb_events SET {as_written} WHERE json_extract(payload, '$.answer') = 'SQLite'")
    assert answer_reuse.settled(db, "a", RELATED) is None
    knowledge.remember_answer(db, "a", RELATED, "DuckDB", choice=True, whole=True, airgap=False)
    assert answer_reuse.settled(db, "a", RELATED)["answer"] == "DuckDB"
    assert "limits.txt" not in str(judge.read[-1])
