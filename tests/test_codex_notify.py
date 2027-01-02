import json
import time

import pytest

from brindle import agents, quota, tmux, workspaces
from brindle.db import Agent
from brindle.profiles import load_profile
from brindle.providers import Codex, LaunchContext


REAL_PULLS = agents.pulls_messages  # conftest patches it off for other tests


# Bottom of a real `tmux capture-pane -p -J -e -t %1234 -S -40` from
# Codex, with trailing padding removed. The model/path is a separate footer
# row ABOVE shortcuts, and is neither faint nor part of the input.
CODEX_EMPTY_PANE = (
    "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n"
    "\n"
    "  \x1b[38;2;246;226;183mGPT-6.1-Sol medium\x1b[39m · "
    "\x1b[38;2;171;223;167m~/.brindle/worktrees/brindle/fix/codex-input-guard\x1b[39m\n"
    "  \x1b[1m?\x1b[0m for shortcuts                  ⚠ "
    "\x1b[38;2;196;167;103m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view\n"
)


@pytest.fixture
def ws(db, repo):
    return workspaces.create(db, str(repo), "feature").workspace


def codex_agent(db, ws, status="processing"):
    a = Agent("c1", ws.id, "developer", "codex", None, "interactive", status, "@0", None, time.time())
    db.add_agent(a)
    return a


@pytest.mark.parametrize("input_text", [
    pytest.param("\n  notes · /tmp/project\n  keep this draft", id="path-in-draft",
                 marks=pytest.mark.variant("a path-like continuation above a blank separator is still user input")),
    "\x1b[2mplaceholder\x1b[22m real input",
    "\x1b[38;5;244mplaceholder\x1b[38;5;196m real input",
])
def test_notify_keeps_typed_input_queued_until_cleared(db, ws, monkeypatch, input_text):
    codex_agent(db, ws)
    db.enqueue("c1", "next step please", None)
    screen = f"Done.\n\n› {input_text}\n\n  ? for shortcuts    90% context left"
    captures, pasted = [], []

    def capture(*a, **k):
        captures.append(k)
        return screen

    monkeypatch.setattr(tmux, "capture", capture)
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))
    agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    assert pasted == []
    assert db.pending_count("c1") == 1
    assert db.get_agent("c1").status == "idle"
    assert captures[-1]["escapes"] is True
    assert agents.flush(db, "c1") is False
    screen = "Done.\n\n› \n\n  ? for shortcuts    90% context left"
    assert agents.flush(db, "c1") is True
    assert pasted == ["next step please"]
    assert db.pending_count("c1") == 0
    assert agents.flush(db, "c1") is False


@pytest.mark.variant("what Codex's notify really sends: a sub-agent's turn and the unsaved title writer's reach "
                     "brindle as the chat's own would, and each ended its turn and took its id")
@pytest.mark.parametrize("thread, source, answer, own", [
    ("main", "cli", '{"title": "the page\'s"}', True),
    ("sub", {"subagent": {"thread_spawn": {}}}, "PEAR", False),
    ("title", None, '{"title": "Ship the page"}', False),   # written while the first turn runs; not saved
])
def test_only_the_chats_own_thread_ends_its_turn_and_names_it(db, ws, monkeypatch, tmp_path, thread, source, answer, own):
    day = tmp_path / "codex" / "sessions" / "2027" / "01" / "01"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))     # the pane's, whatever home brindle uses
    monkeypatch.setattr(agents, "flush", lambda *a, **k: False)
    if source:
        (day / f"rollout-2027-01-01T00-00-00-{thread}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": thread, "source": source}}) + "\n")
    codex_agent(db, ws)
    db.update_agent("c1", session_ref="earlier")
    agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete", "thread-id": thread,
                                                  "last-assistant-message": answer})
    after = db.get_agent("c1")
    assert (after.session_ref, after.status) == ((thread, "idle") if own else ("earlier", "processing"))


def test_plan_session_delivery_when_codex_hides_shortcuts_after_lead(db, ws, monkeypatch):
    from brindle import plans

    agent = codex_agent(db, ws, "idle")
    screen = CODEX_EMPTY_PANE.replace("?", "← for agents · ?").replace("GPT-6.1-Sol", "custom-model")
    sent = []

    def paste(target, body, *, lead, authorize, progress, **kwargs):
        nonlocal screen
        authorize()
        screen = f"› {lead}\n\n  custom-model medium · ~/project\n"
        if not sent:
            screen += "      ⚠ 1 warning · f2 to view\n"
        progress("lead")
        authorize()
        sent.append(body)
        progress("body")
        authorize()
        screen = CODEX_EMPTY_PANE
        progress("submitted")

    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "paste", paste)
    db.add_autopilot(agent.id)
    db.conn.execute("INSERT INTO goal_doc_requests (root_id, requested, offer) VALUES (?, 1, ?)",
                    (agent.id, plans.OFFER_OPEN + "first"))
    plans.answer_offer(db, agent.id, "first", False)
    assert len(sent) == 1
    assert plans.holding(db, agent.id) is None
    db.enqueue(agent.id, "Build the approved plan", None)
    screen = CODEX_EMPTY_PANE
    agents.handle_hook(db, agent.id, "codex-notify", {"type": "agent-turn-complete"})
    assert len(sent) == 2 and sent[-1] == "Build the approved plan"
    assert db.pending_count(agent.id) == 0


def test_real_codex_footer_allows_placeholder_but_protects_grey_input(db, ws, monkeypatch):
    codex_agent(db, ws)
    placeholder = "\x1b[2mAsk Codex to do anything\x1b[0m"
    screen = CODEX_EMPTY_PANE.replace(placeholder, "\x1b[38;2;205;214;244mhalf a request\x1b[39m")
    pasted = []
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))
    db.enqueue("c1", "next step please", None)
    agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    assert pasted == []
    assert db.pending_count("c1") == 1
    screen = CODEX_EMPTY_PANE
    assert agents.flush(db, "c1") is True
    assert pasted == ["next step please"]
    assert db.pending_count("c1") == 0


def test_sweep_delivers_after_midturn_draft(db, ws, monkeypatch):
    from brindle import cull

    codex_agent(db, ws)
    message = db.enqueue("c1", "next step please", None)
    screen = [CODEX_EMPTY_PANE.replace("\x1b[2mAsk Codex to do anything\x1b[0m", "half a request")]
    pasted = []
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes["@0"] = True
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: panes)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen[0])
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))
    now = time.time() + 600

    assert not agents.deliver_through(db, "c1", message)
    cull.sweep(db, now=now)
    assert not pasted and db.pending_count("c1") == 1
    assert db.get_agent("c1").status == "processing"
    screen[0] = CODEX_EMPTY_PANE
    cull.sweep(db, now=now)
    assert pasted == ["next step please"]
    assert db.pending_count("c1") == 0
    cull.sweep(db, now=now)
    assert len(pasted) == 1


# Real Codex 0.171 rows (capture-pane -p -J -e): the status line at 80, 49 and
# 34 columns, where it wraps. Codex colours it, never a draft.
MODEL = "  \x1b[38;2;246;226;183mGPT-6.3-Astra default\x1b[39m · \x1b[38;2;171;223;167m"
WRAP = "\x1b[39m  \x1b[38;2;171;223;167m"
TITLE = "\x1b[39m · \x1b[38;2;245;224;220mCheck long footer title"
EMPTY = "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\n\x1b[0m\n"
FOOTER_80 = (f"{MODEL}~/Projects/brindle/.brindle/worktrees/fix/codex-\n"
             f"{WRAP}wrapped-footer{TITLE} wrapping\n")
FOOTER_49 = (f"{MODEL}~/Projects/\n{WRAP}brindle/.brindle/worktrees/fix/codex-wrapped-\n"
             f"{WRAP}footer{TITLE} wrapping\n")
FOOTER_34 = (f"{MODEL}~/\n{WRAP}Projects/brindle/.brindle/\n"
             f"{WRAP}worktrees/fix/codex-wrapped-…\n")
CODEX_NARROW_PANE = (EMPTY + FOOTER_34 + "\x1b[39m  \x1b[1m←\x1b[0m for agents           ⚠ "
                     "\x1b[38;2;196;167;103m1\x1b[39m · \x1b[1mf2\n")


@pytest.mark.variant("A combined queue and interrupt hint must not strand a mid-turn message after the lead is typed")
def test_midturn_delivery_finishes_after_codex_draws_combined_hints(db, ws, monkeypatch):
    agent = codex_agent(db, ws)
    message_body = "Continue with the next step"
    message = db.enqueue(agent.id, message_body, None)
    screen = CODEX_EMPTY_PANE
    draft = ""
    submitted = []
    body = ""

    def command(name, *args, input=None, authorize=None, **kwargs):
        nonlocal screen, draft, body
        if authorize is not None:
            authorize()
        if name == "load-buffer":
            body = input
        elif name == "send-keys" and args[-1] == "Enter":
            submitted.append(draft)
            draft = ""
            screen = CODEX_EMPTY_PANE
        elif name == "send-keys":
            draft += args[-1]
            screen = (f"\x1b[1m›\x1b[0m {draft}\n\n" + FOOTER_49
                      + "\x1b[39m  \x1b[1mtab\x1b[0m to queue message · \x1b[1mesc\x1b[0m to interrupt\n")
        elif name == "paste-buffer":
            draft += body

    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(tmux, "_tmux", command)

    assert agents.deliver_through(db, agent.id, message)
    assert len(submitted) == 1 and submitted[0].endswith(message_body)
    assert not draft and db.message_delivered(message)


@pytest.mark.parametrize("screen,blocked,draft,ready", [
    pytest.param(EMPTY + FOOTER_80 + "\x1b[39m  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts"
                 "                       ⚠ \x1b[38;2;196;167;103m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view\n",
                 None, "Ask Codex to do anything", True, id="wrapped_footer-empty-shortcuts",
                 marks=pytest.mark.variant("the reported bug: wrapped title rows above the shortcuts row held every message")),
    pytest.param("› \n\n" + FOOTER_34 + "\x1b[39m  \x1b[1m←\x1b[0m for agents           ⚠ "
                 "\x1b[38;2;196;167;103m1\x1b[39m · \x1b[1mf2\n",
                 None, "", True, id="wrapped_footer-empty-bare-prompt",
                 marks=pytest.mark.variant("an empty composer with no placeholder was read as typed into")),
    pytest.param("› \n\n  \x1b[38;2;205;214;244mnotes\x1b[39m · \x1b[38;2;205;214;244m/tmp/project\x1b[39m\n"
                 "  \x1b[38;2;205;214;244mkeep this draft\x1b[39m\n  ← for agents\n",
                 "typing", None, False, id="wrapped_footer-lookalike-bare-prompt",
                 marks=pytest.mark.variant("a themed draft has one colour; only a two-colour status line is a footer")),
    pytest.param("› draft\n  ← for agents\n\n  notes · /tmp/project\n",
                 "typing", "draft\n  ← for agents", False, id="wrapped_footer-lookalike-split-hint",
                 marks=pytest.mark.variant("a hint typed above a path-like paragraph is not that footer's hint row")),
    pytest.param("\x1b[1m›\x1b[0m half a request\n\n" + FOOTER_49 + "\x1b[39m  \x1b[1mtab\x1b[0m to queue message\n",
                 "typing", "half a request", True, id="wrapped_footer-mid-turn-draft",
                 marks=pytest.mark.variant("delivery reads its own text back above the uncoloured mid-turn hint")),
])
def test_codex_wrapped_footer_paste_guard(screen, blocked, draft, ready):
    codex = Codex()
    assert codex.paste_blocked(screen, True) == blocked
    assert codex.composer_text(screen) == draft
    assert codex.launch_ready(screen) == ready


@pytest.mark.variant("Codex has no Stop hook, so an unreported completed turn must notify its parent")
def test_codex_turn_complete_unreported_tells_parent(db, ws, monkeypatch):
    """No Stop hook can remind a Codex worker to report: a turn it ends
    without a result is one its supervisor hears about."""
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@1", None, time.time()))
    db.add_agent(Agent("c1", ws.id, "developer", "codex", "boss", "assign", "unknown", "@0",
                       None, time.time()))
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, **k: sent.append(to))
    agents.hook_main(db, "c1", "codex-notify", json.dumps({"type": "agent-turn-complete"}))
    assert db.get_agent("c1").status == "idle"
    assert sent == ["boss"]


@pytest.mark.variant("a configured goal cannot bypass the Codex reminder interval")
def test_codex_turn_complete_reminds_supervisor_of_unread_mail(db, ws, monkeypatch):
    db.add_agent(Agent("c1", ws.id, "supervisor", "codex", None, "interactive", "processing",
                       "@0", None, time.time()))
    db.add_autopilot("c1")
    db.update_autopilot("c1", goal="Ship it")
    held = db.enqueue_held("c1", "Peer update", "peer")
    claimed = db.claim_notice("c1")
    assert claimed
    db.mark_delivered(db.enqueue("c1", agents.unread_notice(db, claimed), None, notice=True))
    monkeypatch.setattr(agents, "pulls_messages", REAL_PULLS)
    monkeypatch.setattr(agents, "is_alive", lambda a, *_: True)
    monkeypatch.setattr(quota, "refresh_codex", lambda: False)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: "")
    pasted = []
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    event = {"type": "agent-turn-complete"}

    queued = db.enqueue("c1", "Continue with the next step", None)
    agents.handle_hook(db, "c1", "codex-notify", event)
    assert db.message_delivered(queued)
    assert db.pending_count("c1") == 0
    pasted.clear()

    agents.handle_hook(db, "c1", "codex-notify", event)
    assert len(pasted) == 1
    assert "read_messages" in pasted[0]
    assert [m.id for m in db.unread("c1")] == [held]

    agents.handle_hook(db, "c1", "codex-notify", event)
    assert len(pasted) == 1
    now += db.NOTICE_TTL + 1
    agents.handle_hook(db, "c1", "codex-notify", event)
    assert len(pasted) == 2


def test_autopilot_codex_supervisor_is_told_to_keep_going(db, ws, monkeypatch):
    """No Stop hook on Codex: a finished turn is where autopilot nudges it."""
    from brindle import autopilot

    codex_agent(db, ws)
    db.add_autopilot("c1")
    autopilot.set_goal(db, "c1", "Ship it", [("Done", "false", None)])
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: "")
    monkeypatch.setattr(agents, "is_alive", lambda a, *_: True)
    pasted = []
    monkeypatch.setattr(tmux, "paste", lambda target, body, **k: pasted.append(body))
    agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    # One line, like every message brindle sends a supervisor; the rest via read_messages.
    assert len(pasted) == 1 and "\n" not in pasted[0]
    message_id = int(pasted[0].rsplit("message_id=", 1)[1].rstrip(")"))
    assert "Keep going" in agents.full_message(db, "c1", message_id)
    # Repeats are suppressed while the backoff runs: the supervisor is only waiting.
    for _ in range(3):
        agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    assert len(pasted) == 1
    # Once the backoff has passed, a still-idle supervisor is nudged again.
    clock = [time.time() + autopilot.NUDGE_BACKOFF + 1]
    monkeypatch.setattr(autopilot.time, "time", lambda: clock[0])
    agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    assert len(pasted) == 2
    # Capped like any nudge: no endless loop on a supervisor making no progress.
    for _ in range(autopilot.MAX_NUDGES + 2):
        clock[0] += autopilot.NUDGE_BACKOFF + 1
        agents.handle_hook(db, "c1", "codex-notify", {"type": "agent-turn-complete"})
    assert len(pasted) == autopilot.MAX_NUDGES


@pytest.mark.variant("an unsupported supervisor provider must fail cleanly before starting a session")
def test_supervisor_refuses_a_provider_that_cant_supervise(repo, monkeypatch):
    from typer.testing import CliRunner

    from brindle.cli import app

    monkeypatch.chdir(repo)
    res = CliRunner().invoke(app, ["supervisor", "--provider", "subagent"])
    assert res.exit_code != 0 and "can't run the supervisor" in res.output
