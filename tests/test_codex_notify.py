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


# Real Codex 0.171 screens (capture-pane -p -J -e) at 80, 49 and 34 columns,
# where the status line wraps; colours left only on the prompt row.
EMPTY = "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n"
FOOTER_80 = (
    "  GPT-6.3-Astra default · ~/Projects/brindle/.brindle/worktrees/fix/codex-\n"
    "  wrapped-footer · Check long footer title wrapping\n"
)
FOOTER_49 = (
    "  GPT-6.3-Astra default · ~/Projects/\n"
    "  brindle/.brindle/worktrees/fix/codex-wrapped-\n"
    "  footer · Check long footer title wrapping\n"
)
FOOTER_34 = (
    "  GPT-6.3-Astra default · ~/\n"
    "  Projects/brindle/.brindle/\n"
    "  worktrees/fix/codex-wrapped-…\n"
)


@pytest.mark.parametrize("screen,blocked,draft", [
    pytest.param(EMPTY + FOOTER_80 + "  ← for agents · ? for shortcuts                       ⚠ 1 warning · f2 to view\n",
                 None, "Ask Codex to do anything", id="wrapped_footer-empty-shortcuts",
                 marks=pytest.mark.variant("the reported bug: wrapped title rows above the shortcuts row held every message")),
    pytest.param(EMPTY + FOOTER_34 + "  ← for agents           ⚠ 1 · f2\n",
                 None, "Ask Codex to do anything", id="wrapped_footer-empty-short-hint",
                 marks=pytest.mark.variant("a narrow hint row drops '? for shortcuts', which launch_ready looked for")),
    pytest.param("\x1b[1m›\x1b[0m half a request\n\n" + FOOTER_49 + "                        ⚠ 1 warning · f2 to view\n",
                 "typing", "half a request", id="wrapped_footer-draft",
                 marks=pytest.mark.variant("delivery reads its own typed text back with the shortcuts row hidden")),
    # No warning, so no row under a draft: only the status line's colour tells it apart.
    pytest.param("\x1b[1m›\x1b[0m half a request\n\n"
                 "  \x1b[38;2;246;226;183mGPT-6.3-Astra default\x1b[39m · \x1b[38;2;171;223;167m~/Projects/\n"
                 "\x1b[39m  \x1b[38;2;171;223;167mbrindle/.brindle/worktrees/fix/codex-wrapped-\n"
                 "\x1b[39m  \x1b[38;2;171;223;167mfooter\x1b[39m · \x1b[38;2;245;224;220mCheck long footer title wrapping\n"
                 "\x1b[39m\n",
                 "typing", "half a request", id="wrapped_footer-draft-no-hint",
                 marks=pytest.mark.variant("with no warning or hint row, delivery still reads its own text back")),
    pytest.param("› half a request\n\n  notes · /tmp/project\n  keep this draft\n",
                 "typing", None, id="wrapped_footer-lookalike-paragraph",
                 marks=pytest.mark.variant("a later draft paragraph is never clipped as a footer, stalling delivery")),
    pytest.param("›\n\n  notes · /tmp/project\n  keep this draft\n  ? for shortcuts\n",
                 "typing", "\n\n  notes · /tmp/project\n  keep this draft", id="wrapped_footer-lookalike-draft",
                 marks=pytest.mark.variant("draft rows under an empty prompt are never taken for wrapped status rows")),
])
def test_codex_wrapped_footer_paste_guard(screen, blocked, draft):
    codex = Codex()
    assert codex.paste_blocked(screen, True) == blocked
    assert codex.composer_text(screen) == draft
    if blocked is None:
        assert codex.launch_ready(screen)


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
    assert db.claim_notice("c1")  # The arrival notice has already gone out.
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
