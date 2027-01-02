"""Codex pane deliveries that stopped with only brindle's lead in the composer.

Each test runs the real dispatch (agents.flush, tmux.paste, the inbox) against
a composer that draws what Codex 0.171 draws: only tmux itself is faked.
"""
import json
import re
import textwrap
import time
from types import SimpleNamespace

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
        self.typed_at = float(int(time.time()) - 600)   # a client shows the pane, idle since before any delivery
        self.back = 0                                   # how far the cursor was moved back from the draft's end
        self.ignores_enter, self.marker = False, None   # tmux takes the key, Codex doesn't; how it draws a large paste

    def _tmux(self, name, *args, input=None, authorize=None, **kwargs):
        if authorize is not None:
            authorize()
        if name == "load-buffer":
            self.buffer = input
        elif name == "paste-buffer":
            self._wrote("body", self.buffer)
        elif name == "send-keys" and args[-1] == "Enter":
            if not self.ignores_enter:
                self.submitted.append(self.draft)
                self.draft = ""
            self.after.pop("enter", lambda: None)()
        elif name == "send-keys" and "-l" in args:
            self._wrote("lead", args[-1])
        elif name == "send-keys" and args[-1] == "C-u":
            self.draft = self.draft[:self.draft.rfind("\n") + 1]
        elif name == "display-message":
            rows = SGR.sub("", self._screen()).splitlines()
            prompt = max(i for i, row in enumerate(rows) if row.startswith("›"))
            space = len(self.draft) - len(self.draft.rstrip(" "))
            last = self._rows()[-1]
            x = 2 + len(last) + last.count("界") + space - self.back
            return SimpleNamespace(stdout=f"{x}\t{prompt + len(self._rows()) - 1}\n", returncode=0)

    def _wrote(self, what, text):
        assert not self.dialog, "keys typed into an approval would answer it"
        self.draft += text
        self.after.pop(what, lambda: None)()

    def _rows(self):
        draft = self.marker or self.draft
        return [row for line in draft.split("\n") for row in textwrap.wrap(line, self.width - 2) or [""]]

    def capture(self, *args, escapes=False, **kwargs):
        return self._screen() if escapes else SGR.sub("", self._screen())

    def _screen(self):
        if self.dialog:
            return self.transcript + self.dialog
        if self.draft:
            return f"{self.transcript}\x1b[1m›\x1b[0m " + "\n  ".join(self._rows()) + "\n\n" + self.footer
        return (f"{self.transcript}\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n{self.footer}"
                "  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts\n")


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


def _die_after_the_lead(db, pane, monkeypatch, cleanup=False):
    """The delivering process ends with its lead typed and unrecorded."""
    def stop():
        raise Killed

    pane.after["lead"] = stop
    with monkeypatch.context() as dying:
        if not cleanup:
            dying.setattr(db, "requeue_claimed", lambda *a: None)
        with pytest.raises(Killed):
            agents.flush(db, "c1")
    assert pane.draft == LEAD


def _delivers(db, pane, message):
    """The next flush puts ``message`` in whole, once."""
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "next step"] and pane.draft == ""
    assert db.message_delivered(message) and db.mark("c1", "pane-delivery") is None


@pytest.mark.parametrize("status, footer", [
    pytest.param("idle", FOOTER, id="idle", marks=pytest.mark.variant(
        "Approval text above a recovered idle composer must not strand its message")),
    pytest.param("idle", SGR.sub("", FOOTER), id="plain-status", marks=pytest.mark.variant(
        "The final Enter check must preserve the detached plain status line when masking the draft")),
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


@pytest.mark.variant("Claude's old transcript question must not block its worker's Enter")
def test_a_claude_worker_can_receive_an_answer_to_a_transcript_question(db, pane, monkeypatch):
    worker = Agent("w1", db.get_agent("c1").workspace_id, "developer", "claude", "c1", "worker",
                   "idle", "@0", None, time.time())
    db.add_agent(worker)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: (
        f"● Do you want to proceed?\n\n❯ {pane.draft}\n────────────────\n  ? for shortcuts\n"))

    message = db.enqueue(worker.id, "yes", None)

    assert agents.flush(db, worker.id)
    assert pane.submitted == [LEAD + "yes"] and db.message_delivered(message)


@pytest.mark.parametrize("mode", [
    pytest.param("interactive", marks=pytest.mark.variant("an approval drawn after the lead must hold the body")),
    pytest.param("assign", marks=pytest.mark.variant("a worker's pane too: its body never goes into the approval")),
])
def test_a_live_approval_after_the_lead_takes_no_keys(db, pane, mode):
    db.update_agent("c1", mode=mode)
    pane.transcript = ANSWERED
    message = db.enqueue("c1", "next step", None)
    pane.after["lead"] = lambda: setattr(pane, "dialog", APPROVAL)
    assert agents.flush(db, "c1") is False
    assert agents.flush(db, "c1") is False
    assert pane.submitted == [] and pane.draft == LEAD
    pane.dialog = ""
    _delivers(db, pane, message)


@pytest.mark.parametrize("cleanup", [
    pytest.param(False, id="killed", marks=pytest.mark.variant(
        "no cleanup ran: the mark survives, and resuming must accept one with no stage")),
    pytest.param(True, id="interrupted", marks=pytest.mark.variant(
        "a process that unwinds must not drop the only record of the lead it typed")),
])
def test_a_lead_typed_but_never_recorded_is_finished_once(db, pane, monkeypatch, cleanup):
    message = db.enqueue("c1", "next step", None)
    _die_after_the_lead(db, pane, monkeypatch, cleanup)
    pane.draft += "wait"   # the person typed onto it: theirs, neither sent nor erased
    assert agents.flush(db, "c1") is False
    assert pane.draft == LEAD + "wait" and pane.submitted == []
    pane.draft = LEAD
    _delivers(db, pane, message)


@pytest.mark.parametrize("when", [
    "lead",
    pytest.param("body", marks=pytest.mark.variant("read between the paste and its Enter: the whole notice is left")),
    pytest.param("wide-body", marks=pytest.mark.variant("a wide character occupies two terminal cells during erase")),
])
def test_a_notice_read_while_it_is_typed_leaves_the_composer_empty(db, pane, when):
    if when == "wide-body":
        db.enqueue_held("c1", "Peer update", None)
        db.enqueue("c1", "Unread mail from 界", None, notice=True)
        when = "body"
    else:
        _notice(db)
    read = []
    pane.after[when] = lambda: read.extend(db.read_held("c1"))
    agents.flush(db, "c1")
    assert [m.body for m in read] == ["Peer update"]
    assert pane.submitted == [] and pane.draft == "" and db.mark("c1", "pane-delivery") is None
    _delivers(db, pane, db.enqueue("c1", "next step", None))


@pytest.mark.parametrize("width", [
    pytest.param(200, id="wide", marks=pytest.mark.variant("the process that typed it is gone: a later flush erases it")),
    pytest.param(24, id="wrapped", marks=pytest.mark.variant("a lead Codex wrapped is recognized by its last row's cursor")),
])
def test_a_notice_read_after_its_process_died_is_erased(db, pane, monkeypatch, width):
    pane.width = width
    _notice(db)
    _die_after_the_lead(db, pane, monkeypatch)
    db.read_held("c1")
    _delivers(db, pane, db.enqueue("c1", "next step", None))


@pytest.mark.parametrize("draft, back, typed", [
    pytest.param(LEAD.replace("this message", "this  message"), 0, "same", id="space", marks=pytest.mark.variant(
        "a space added inside the lead makes the draft the person's")),
    pytest.param(LEAD + "\n", 0, "same", id="newline-after", marks=pytest.mark.variant(
        "only the cursor shows a trailing newline")),
    pytest.param(LEAD, 5, "same", id="cursor", marks=pytest.mark.variant(
        "Ctrl-U from a moved cursor would erase only part of it")),
    pytest.param(LEAD.replace("this message", "this\nmessage"), 0, "later", id="line-break", marks=pytest.mark.variant(
        "a line break added at a space draws like a wrapped row: only the key press tells")),
    pytest.param(LEAD, 0, "detached", id="detached", marks=pytest.mark.variant(
        "nobody attached now says nothing of who was")),
])
def test_a_retired_lead_the_person_may_have_edited_is_never_erased(db, pane, monkeypatch, draft, back, typed):
    _notice(db)
    _die_after_the_lead(db, pane, monkeypatch)
    db.read_held("c1")
    message = db.enqueue("c1", "next step", None)
    pane.draft, pane.back = draft, back
    pane.typed_at = {"same": pane.typed_at, "later": pane.typed_at + 300, "detached": None}[typed]
    assert agents.flush(db, "c1") is False
    assert pane.draft == draft and pane.submitted == []
    pane.draft, pane.back = "", 0   # the person cleared it
    _delivers(db, pane, message)


@pytest.mark.parametrize("stage, draft", [
    pytest.param("body", LEAD + "next\nstep", id="body", marks=pytest.mark.variant(
        "a line break the person put in the body")),
    pytest.param("lead", LEAD.replace("this message", "this\nmessage"), id="lead", marks=pytest.mark.variant(
        "a line break the person put in the lead, which draws like a wrapped row")),
    pytest.param(None, LEAD, id="unwritten", marks=pytest.mark.variant(
        "a claim that never began writing is no evidence the text is brindle's")),
    pytest.param(None, LEAD + "next step", id="unwritten-body", marks=pytest.mark.variant(
        "nor is the whole message there: only its Enter is left to press")),
])
def test_a_draft_that_may_not_be_brindles_is_never_submitted(db, pane, stage, draft):
    message = db.enqueue("c1", "next step", None)
    db.record_pane_delivery(message, "c1", json.dumps(
        {"message_id": message, "pane": "@0", "server": agents.server_of(db.get_agent("c1")), "provider": "codex",
         "body": "next step", "lead": LEAD.strip(), "stage": stage, "input": pane.typed_at}))
    pane.draft, pane.typed_at = draft, pane.typed_at + 300
    assert agents.flush(db, "c1") is False
    assert pane.draft == draft and pane.submitted == [] and not db.message_delivered(message)


@pytest.mark.variant("Codex wraps the lead itself in a narrow pane, which read as someone else's text")
def test_a_lead_wrapped_by_a_narrow_pane_is_still_brindles(db, pane):
    pane.width, pane.footer = 24, WRAPPED_FOOTER
    _delivers(db, pane, db.enqueue("c1", "next step", None))


@pytest.mark.variant("the person types while the receipt write waits: Enter is judged on the pane after it")
def test_typing_during_the_receipt_write_withholds_enter(db, pane, monkeypatch):
    db.enqueue("c1", "next step", None)
    record, typed = db.record_pane_delivery, []

    def slow_record(message_id, agent_id, state, **kwargs):
        if json.loads(state).get("entered") and not typed:   # waiting behind another writer: the person types
            typed.append(True)
            pane.draft += " and also"
            pane.typed_at = time.time()
        return record(message_id, agent_id, state, **kwargs)

    monkeypatch.setattr(db, "record_pane_delivery", slow_record)
    agents.flush(db, "c1")
    assert pane.submitted == [] and pane.draft == LEAD + "next step and also"


@pytest.mark.variant("a live unrecorded lead whose cursor the person moved: the body is never pasted mid-line")
def test_a_lead_left_with_the_cursor_moved_is_not_resumed(db, pane, monkeypatch):
    message = db.enqueue("c1", "next step", None)
    _die_after_the_lead(db, pane, monkeypatch)
    pane.back = 5        # they moved the cursor into it, then stopped typing
    assert agents.flush(db, "c1") is False
    assert pane.draft == LEAD and pane.submitted == [] and not db.message_delivered(message)
    pane.back = 0
    _delivers(db, pane, message)


@pytest.mark.parametrize("when", [
    pytest.param("body", marks=pytest.mark.variant("an approval raised once the body is in must not take Enter")),
    pytest.param("body-with-footer", marks=pytest.mark.variant(
        "a numbered approval with a shortcuts footer must still hold Enter")),
    pytest.param("body-with-wrapped-heading", marks=pytest.mark.variant(
        "a narrow pane can wrap the heading of a live approval")),
    pytest.param("receipt", marks=pytest.mark.variant(
        "an approval raised while the Enter receipt write waits must not take the key either")),
])
def test_an_approval_raised_before_enter_takes_no_key(db, pane, monkeypatch, when):
    if when != "body-with-wrapped-heading":
        pane.transcript = ANSWERED
    db.set_status("c1", "processing")
    message = db.enqueue("c1", "next step", None)
    if when.startswith("body"):
        dialog = APPROVAL + ("  ? for shortcuts\n" if when != "body" else "")
        if when == "body-with-wrapped-heading":
            dialog = dialog.replace("the following command", "the\n  following command")
        pane.after["body"] = lambda: setattr(pane, "dialog", dialog)
    else:
        record = db.record_pane_delivery

        def slow_record(message_id, agent_id, state, **kwargs):
            if json.loads(state).get("entered"):
                pane.dialog = APPROVAL
            return record(message_id, agent_id, state, **kwargs)

        monkeypatch.setattr(db, "record_pane_delivery", slow_record)
    agents.flush(db, "c1")
    assert pane.submitted == [] and pane.dialog and not db.message_delivered(message)


@pytest.mark.parametrize("choice", [
    pytest.param("1.", marks=pytest.mark.variant("Approval language inside a draft must allow Enter")),
    pytest.param("› 1.", marks=pytest.mark.variant("An indented choice in a quoted approval is not a prompt")),
])
def test_a_message_quoting_an_approval_is_delivered(db, pane, choice):
    body = f"Would you like to run the following command?\n{choice} Yes, proceed (y)\nPress enter to confirm or esc to cancel"
    message = db.enqueue("c1", body, None)
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + body] and db.message_delivered(message)


@pytest.mark.variant("the pane moves during the last capture before Enter: the key never goes to the old one")
def test_a_pane_change_during_the_last_capture_sends_no_enter(db, pane, monkeypatch):
    message = db.enqueue("c1", "next step", None)
    capture, moved = pane.capture, []

    def moving(*args, **kwargs):
        if pane.draft == LEAD + "next step" and not moved:   # the look right before Enter
            moved.append(True)
            db.update_agent("c1", tmux_window="@9")
        return capture(*args, **kwargs)

    monkeypatch.setattr(tmux, "capture", moving)
    agents.flush(db, "c1")
    assert moved and pane.submitted == [] and not db.message_delivered(message)


@pytest.mark.variant("the person types during the last capture before Enter: input is judged after it")
def test_typing_during_the_last_capture_withholds_enter(db, pane, monkeypatch):
    message = db.enqueue("c1", "next step", None)
    capture, typed = pane.capture, []

    def typing(*args, **kwargs):
        screen = capture(*args, **kwargs)
        if pane.draft == LEAD + "next step" and not typed:   # the look right before Enter
            typed.append(True)
            pane.draft, pane.typed_at = pane.draft + "?", pane.typed_at + 100
        return screen

    monkeypatch.setattr(tmux, "capture", typing)
    agents.flush(db, "c1")
    assert typed and pane.submitted == [] and not db.message_delivered(message)


@pytest.mark.parametrize("mode", [
    pytest.param("interactive", marks=pytest.mark.variant("the session's own pane, the person watching it")),
    pytest.param("assign", marks=pytest.mark.variant("a worker's pane, its approvals answered by brindle")),
])
def test_an_approval_raised_mid_delivery_is_left_to_be_answered_then_the_message_goes_in_once(db, pane, mode):
    db.update_agent("c1", mode=mode)
    message = db.enqueue("c1", "next step", None)
    pane.after["body"] = lambda: setattr(pane, "dialog", APPROVAL)
    agents.flush(db, "c1")
    for _ in range(5):                        # sweeps while it is up: no key, nothing new for anyone
        agents.flush(db, "c1")
    assert pane.submitted == [] and pane.dialog == APPROVAL
    assert db.conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 1
    pane.dialog = ""                          # answered (brindle's rules, a supervisor, or the person)
    assert agents.flush(db, "c1") is True
    agents.flush(db, "c1")
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.variant("a quoted approval left in the composer by an ignored Enter is resumed, not stalled")
def test_a_message_quoting_an_approval_whose_enter_was_ignored_goes_in_later(db, pane):
    body = "Would you like to run the following command?\n1. Yes, proceed (y)\nPress enter to confirm or esc to cancel"
    message = db.enqueue("c1", body, None)
    pane.ignores_enter = True
    agents.flush(db, "c1")
    pane.ignores_enter = False
    assert not db.message_delivered(message)
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + body] and db.message_delivered(message)


@pytest.mark.variant("a worker's pane moves while its lead is awaited: the body never goes to the old one")
def test_a_worker_pane_move_while_its_lead_draws_sends_no_body(db, pane, monkeypatch):
    db.update_agent("c1", mode="assign")
    message = db.enqueue("c1", "next step", None)
    real, moved = agents._lead_drawn, []

    def moving(*args, **kwargs):
        seen = real(*args, **kwargs)
        if not moved:
            moved.append(True)
            db.update_agent("c1", tmux_window="@9")
        return seen

    monkeypatch.setattr(agents, "_lead_drawn", moving)
    agents.flush(db, "c1")
    assert moved and pane.draft == LEAD and pane.submitted == [] and not db.message_delivered(message)
