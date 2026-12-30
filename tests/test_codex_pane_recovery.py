"""Codex pane deliveries that stopped with only brindle's lead in the composer.

Each test runs the real dispatch (agents.flush, tmux.paste, the inbox) against
a composer that draws what Codex 0.171 draws: only tmux itself is faked.
"""
import json
import re
import textwrap
import time

import pytest

from brindle import agents, tmux, workspaces
from brindle.db import Agent

LEAD = "brindle delivered this message: "
SGR = re.compile(r"\x1b\[[0-9;]*m")
MODEL = "  \x1b[38;2;246;226;183mGPT-6.3-Astra default\x1b[39m · \x1b[38;2;171;223;167m"
FOOTER = f"{MODEL}~/Projects/brindle\x1b[39m\n"
WRAPPED_FOOTER = f"{MODEL}~/Projects/\n\x1b[39m  \x1b[38;2;171;223;167mbrindle/worktrees/codex\x1b[39m\n"
ANSWERED = ("  Would you like to run the following command?\n\n  $ make test\n\n"
            "✔ You approved codex to run make test this time\n\n• Ran make test\n\n")
APPROVAL = ("  Would you like to run the following command?\n\n  $ make deploy\n\n"
            "› 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n\n"
            "  Press enter to confirm or esc to cancel\n")


class Killed(BaseException):
    """The delivering process stopped here."""


class Pane:
    """Codex's composer behind tmux: keys go in, captures come out."""

    def __init__(self):
        self.transcript, self.footer, self.width = "Done.\n\n", FOOTER, 200
        self.draft, self.buffer, self.dialog = "", "", ""
        self.submitted, self.after = [], {}
        self.typed_at = None

    def _tmux(self, name, *args, input=None, authorize=None, **kwargs):
        if authorize is not None:
            authorize()
        if name == "load-buffer":
            self.buffer = input
        elif name == "paste-buffer":
            self._wrote("body", self.buffer)
        elif name == "send-keys" and args[-1] == "Enter":
            self.submitted.append(self.draft)
            self.draft = ""
        elif name == "send-keys" and "-l" in args:
            self._wrote("lead", args[-1])
        elif name == "send-keys" and args[-1] == "C-u":
            self.draft = self.draft[:self.draft.rfind("\n") + 1]

    def _wrote(self, what, text):
        assert not self.dialog, "keys typed into an approval would answer it"
        self.draft += text
        self.after.pop(what, lambda: None)()

    def capture(self, *args, escapes=False, **kwargs):
        if self.dialog:
            screen = self.transcript + self.dialog
        elif self.draft:
            rows = [row for line in self.draft.split("\n")
                    for row in textwrap.wrap(line, self.width - 2) or [""]]
            screen = f"{self.transcript}\x1b[1m›\x1b[0m " + "\n  ".join(rows) + "\n\n" + self.footer
        else:
            screen = (f"{self.transcript}\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n{self.footer}"
                      "  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts\n")
        return screen if escapes else SGR.sub("", screen)


@pytest.fixture
def pane(db, repo, monkeypatch):
    ws = workspaces.create(db, str(repo), "feature").workspace
    db.add_agent(Agent("c1", ws.id, "supervisor", "codex", None, "interactive", "idle", "@0", None, time.time()))
    pane = Pane()
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes["@0"] = True
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: panes)
    monkeypatch.setattr(tmux, "capture", pane.capture)
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **k: pane.typed_at)
    monkeypatch.setattr(tmux, "_tmux", pane._tmux)
    return pane


def _notice(db):
    """A held message and the queued notice that announces it."""
    db.enqueue_held("c1", "Peer update", None)
    return db.enqueue("c1", "brindle (12:00:00): 1 new message (from w1). Call read_messages.", None, notice=True)


def _mark(db):
    return json.loads(db.mark("c1", "pane-delivery") or "null")


@pytest.mark.parametrize("status, footer", [
    pytest.param("idle", FOOTER, id="idle"),
    pytest.param("processing", WRAPPED_FOOTER, id="mid-turn", marks=pytest.mark.variant(
        "mid-turn, a status line that wraps is recognized only with the capture's colours")),
])
def test_an_answered_approval_above_the_composer_holds_nothing_back(db, pane, status, footer):
    pane.transcript, pane.footer = ANSWERED, footer
    db.set_status("c1", status)
    message = db.enqueue("c1", "next step", None)
    assert agents.screen_status(db, db.get_agent("c1"), gap=0) != "waiting"
    assert agents.flush(db, "c1") or db.message_delivered(message)
    assert pane.submitted == [LEAD + "next step"]
    assert pane.draft == "" and db.message_delivered(message)


@pytest.mark.variant("an approval drawn after the lead must hold the body until it is answered")
def test_a_live_approval_after_the_lead_takes_no_keys(db, pane):
    pane.transcript = ANSWERED
    message = db.enqueue("c1", "next step", None)
    pane.after["lead"] = lambda: setattr(pane, "dialog", APPROVAL)
    assert agents.flush(db, "c1") is False
    assert agents.flush(db, "c1") is False
    assert pane.submitted == [] and pane.draft == LEAD
    pane.dialog = ""
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.parametrize("cleanup", [
    pytest.param(False, id="killed", marks=pytest.mark.variant(
        "no cleanup ran: the mark survives, and resuming must accept one with no stage")),
    pytest.param(True, id="interrupted", marks=pytest.mark.variant(
        "a process that unwinds must not drop the only record of the lead it typed")),
])
def test_a_lead_typed_but_never_recorded_is_finished_once(db, pane, monkeypatch, cleanup):
    message = db.enqueue("c1", "next step", None)

    def stop():
        raise Killed

    pane.after["lead"] = stop
    with monkeypatch.context() as dying:
        if not cleanup:
            dying.setattr(db, "requeue_claimed", lambda *a: None)
        with pytest.raises(Killed):
            agents.flush(db, "c1")
    assert pane.draft == LEAD and not db.message_delivered(message)

    pane.draft += "wait"   # the person typed onto it: theirs, neither sent nor erased
    assert agents.flush(db, "c1") is False
    assert pane.draft == LEAD + "wait" and pane.submitted == []
    pane.draft = LEAD
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.parametrize("when", [
    "lead",
    pytest.param("body", marks=pytest.mark.variant("read between the paste and its Enter: the whole notice is left")),
])
def test_a_notice_read_while_it_is_typed_leaves_the_composer_empty(db, pane, when):
    _notice(db)
    read = []
    pane.after[when] = lambda: read.extend(db.read_held("c1"))
    agents.flush(db, "c1")
    assert [m.body for m in read] == ["Peer update"]
    assert pane.submitted == [] and pane.draft == "" and _mark(db) is None

    message = db.enqueue("c1", "next step", None)
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.variant("the lead of a notice read after its delivery stopped is erased only while it is exactly that")
def test_a_stopped_notice_read_later_never_erases_the_persons_text(db, pane):
    _notice(db)
    pane.after["lead"] = lambda: setattr(pane, "typed_at", time.time())   # a key pressed as the lead went in
    assert agents.flush(db, "c1") is False
    assert _mark(db)["stage"] == "lead"
    db.read_held("c1")
    message = db.enqueue("c1", "next step", None)

    assert agents.flush(db, "c1") is False   # they pressed a key just now
    assert pane.draft == LEAD
    pane.typed_at = time.time() - 60
    pane.draft = LEAD + "my own words"
    assert agents.flush(db, "c1") is False
    assert pane.draft == LEAD + "my own words" and pane.submitted == []
    pane.draft = LEAD
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.variant("Codex wraps the lead itself in a narrow pane, which read as someone else's text")
def test_a_lead_wrapped_by_a_narrow_pane_is_still_brindles(db, pane):
    pane.width, pane.footer = 24, WRAPPED_FOOTER
    message = db.enqueue("c1", "next step", None)
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)
