"""When a message typed into Codex counts as delivered.

tmux accepting Enter is no receipt, and neither is a finished turn whose input
reads like the message. As in test_codex_pane_recovery, the real dispatch runs
against a composer that draws what Codex draws: only tmux itself is faked.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from brindle import agents, tmux
from brindle.db import Agent
from test_codex_pane_recovery import FOOTER, LEAD, Killed, Pane, pane  # noqa: F401 - pane is a fixture

SESSION = "0199c0de-0000-7000-8000-000000000001"


@pytest.fixture(autouse=True)
def one_look(monkeypatch):
    monkeypatch.setattr(agents, "ENTER_TAKEN_WITHIN", 0.0)


@pytest.fixture
def rollout(db, pane):  # noqa: F811
    """Codex's own record of the session: ``rollout(text, ago)`` adds an input it took in."""
    folder = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "30"
    folder.mkdir(parents=True)
    path = folder / f"rollout-2026-12-30T00-00-00-{SESSION}.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": SESSION}}) + "\n")
    db.update_agent("c1", session_ref=SESSION)

    def took(text, ago=0.0):
        stamp = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat()
        with path.open("a") as f:
            f.write(json.dumps({"timestamp": stamp, "type": "event_msg",
                                "payload": {"type": "user_message", "message": text}}) + "\n")
    return took


def _turn_ends(db, *inputs):
    agents.handle_hook(db, "c1", "codex-notify", {
        "type": "agent-turn-complete", "thread-id": SESSION, "input-messages": list(inputs)})


def _stuck(db, pane, body="next step"):  # noqa: F811
    """A message whose Enter tmux took and Codex didn't."""
    message = db.enqueue("c1", body, None)
    pane.ignores_enter = True
    agents.flush(db, "c1")
    pane.ignores_enter = False
    return message


def _person_empties(pane):  # noqa: F811
    pane.draft, pane.typed_at = "", pane.typed_at + 300


@pytest.mark.variant("the reported bug, through send_message: its sender must not be told it was delivered")
def test_a_peer_message_left_in_the_composer_is_not_delivered(db, pane, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    boss = db.get_agent("c1")
    db.add_agent(Agent("peer", boss.workspace_id, "supervisor", "codex", None, "interactive", "idle", "@1", None,
                       time.time()))
    pane.ignores_enter = True
    status = agents.send_message(db, "c1", "The branch is ready", sender_id="peer")
    draft = pane.draft
    assert "The branch is ready" in draft and pane.submitted == []
    assert status == "queued" and db.pending_count("c1") == 1
    # Still whole and nobody touched it: only its Enter is pressed again.
    pane.ignores_enter = False
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [draft] and pane.draft == "" and db.pending_count("c1") == 0


@pytest.mark.variant("A delayed redraw keeps the processing claim and waits before checking again")
def test_a_delayed_receipt_keeps_the_processing_claim(db, pane, monkeypatch):  # noqa: F811
    db.update_agent("c1", status_since=1.0)
    message = db.enqueue("c1", "next step", None)
    taken_in = agents._taken_in
    redraw = False
    checked_before_redraw = False

    def check(*args):
        nonlocal checked_before_redraw
        if not redraw:
            assert not checked_before_redraw
            checked_before_redraw = True
        return taken_in(*args)

    def draw_turn(_deadline, _seconds):
        nonlocal redraw
        assert checked_before_redraw
        redraw = True
        pane.submitted.append(pane.draft)
        pane.draft = ""

    pane.ignores_enter = True
    monkeypatch.setattr(agents, "ENTER_TAKEN_WITHIN", 2.0)
    monkeypatch.setattr(agents.processes.Deadline, "left", lambda _: 1.0)
    monkeypatch.setattr(agents.processes.Deadline, "wait", draw_turn)
    monkeypatch.setattr(agents, "_taken_in", check)

    assert agents.flush(db, "c1") is True
    agent = db.get_agent("c1")
    assert agent.status == "processing" and agent.status_since > 1.0
    assert db.message_delivered(message) and pane.submitted == [LEAD + "next step"]


@pytest.mark.parametrize("status", [
    pytest.param("idle", marks=pytest.mark.variant("a second message with the same words waits for its own turn")),
    pytest.param("processing", marks=pytest.mark.variant("a mid-turn send Codex queued is accepted too")),
])
def test_a_message_codex_takes_is_delivered_once_and_the_queue_goes_on(db, pane, rollout, status):  # noqa: F811
    db.set_status("c1", status)
    first, second = db.enqueue("c1", "next step", None), db.enqueue("c1", "next step", None)
    assert agents.flush(db, "c1") is True
    assert db.message_delivered(first) and not db.message_delivered(second)
    rollout(LEAD + "next step")
    _turn_ends(db, LEAD + "next step")
    assert db.message_delivered(second) and pane.submitted == [LEAD + "next step"] * 2


@pytest.mark.parametrize("how, delivered", [
    pytest.param("sent", True, id="sent", marks=pytest.mark.variant(
        "the person's own Return is a delivery once Codex has recorded it")),
    pytest.param("sent with a reply", True, id="sent-with-a-reply", marks=pytest.mark.variant(
        "the person's words typed onto it went in with the message")),
    pytest.param("sent, unrecorded", False, id="unrecorded", marks=pytest.mark.variant(
        "with no rollout to read, sent and cleared look alike: neither counted nor typed again")),
    pytest.param("cleared", False, id="cleared", marks=pytest.mark.variant(
        "an emptied composer alone is no receipt once the person pressed a key")),
])
def test_a_stuck_message_the_person_sends_or_clears_is_never_typed_again(db, pane, rollout, how, delivered):  # noqa: F811
    message = _stuck(db, pane)
    sent = pane.draft + (" and tell me" if "reply" in how else "")
    _person_empties(pane)
    if how == "sent, unrecorded":
        for f in Path(os.environ["CODEX_HOME"]).rglob("rollout-*"):
            f.unlink()
    elif how != "cleared":
        rollout(sent)
    _turn_ends(db, *([] if how == "cleared" else [sent]))
    assert db.message_delivered(message) is delivered
    assert pane.submitted == [] and db.pending_count("c1") == 0
    following = db.enqueue("c1", "the one after", None)
    assert agents.flush(db, "c1") is True
    assert pane.submitted == [LEAD + "the one after"] and db.message_delivered(following)


@pytest.mark.parametrize("said, ago, draft", [
    pytest.param(LEAD + "next step", 60.0, "left", id="edited-draft", marks=pytest.mark.variant(
        "the person's edited draft is still in the composer when the old notify arrives")),
    pytest.param(LEAD + "next step", 60.0, "cleared", id="repeated", marks=pytest.mark.variant(
        "the same words, taken in before this message was typed")),
    pytest.param(LEAD + "next step, then stop", 0.0, "cleared", id="longer", marks=pytest.mark.variant(
        "an earlier brindle message, taken in late, that starts the same way")),
    pytest.param("What is this? " + LEAD + "next step", 0.0, "cleared", id="quoted", marks=pytest.mark.variant(
        "a new input that quotes the whole message is not the message going in")),
])
def test_another_turns_input_never_settles_a_message(db, pane, rollout, said, ago, draft):  # noqa: F811
    if "then stop" in said:
        db.mark_delivered(db.enqueue("c1", "next step, then stop", None))
    message = _stuck(db, pane)
    rollout(said, ago)
    if draft == "cleared":
        _person_empties(pane)
    else:
        pane.typed_at += 300   # a key pressed since: the draft is no longer brindle's to submit
        pane.draft += "?"
    _turn_ends(db, said)
    assert not db.message_delivered(message)
    assert pane.submitted == [] and db.pending_count("c1") == (draft == "left")


@pytest.mark.parametrize("earlier, stopped_at, both, delivered, typed_again", [
    pytest.param("next step", "lead", False, True, True, id="after-the-lead", marks=pytest.mark.variant(
        "the second's body was never written: counted delivered, it would be lost")),
    pytest.param("next step", "body", False, False, False, id="after-the-body", marks=pytest.mark.variant(
        "the second could have been sent by hand, so it isn't typed again either")),
    pytest.param("next step", "enter", False, False, False, id="enter-ignored", marks=pytest.mark.variant(
        "brindle's Enter doesn't make the first one's record the second's")),
    pytest.param("next  step", "enter", False, False, False, id="spacing", marks=pytest.mark.variant(
        "earlier input with different spacing still accounts for the normalized receipt")),
    pytest.param("next step", "enter", True, True, False, id="both-recorded", marks=pytest.mark.variant(
        "a record for each of them is a receipt for the second")),
])
def test_an_earlier_message_with_the_same_words_taken_in_late_is_not_this_one(  # noqa: F811
        db, pane, rollout, earlier, stopped_at, both, delivered, typed_again):
    db.set_status("c1", "processing")
    first = db.enqueue("c1", earlier, None)
    assert agents.flush(db, "c1") is True and db.message_delivered(first)   # Codex holds it for its turn
    if stopped_at == "enter":
        second = _stuck(db, pane)
    else:
        second = db.enqueue("c1", "next step", None)
        pane.after[stopped_at] = lambda: setattr(pane, "typed_at", pane.typed_at + 100)
        agents.flush(db, "c1")
    assert pane.draft and not db.message_delivered(second)
    rollout(LEAD + earlier)
    if both:
        rollout(LEAD + "next step")
    _person_empties(pane)
    _turn_ends(db, LEAD + "next step")
    assert db.message_delivered(second) is delivered and db.pending_count("c1") == 0
    assert pane.submitted == [LEAD + earlier] + [LEAD + "next step"] * typed_again


@pytest.mark.parametrize("working", [
    True, pytest.param(False, marks=pytest.mark.variant("no hook would end a turn that isn't running"))])
def test_a_message_taken_in_late_marks_the_turn_it_started(db, pane, working):  # noqa: F811
    message = _stuck(db, pane)
    pane.draft = ""   # with no key pressed: brindle's Enter, acted on late
    pane.transcript = "Done.\n\n• Working (3s • esc to interrupt)\n\n" if working else "Press esc to interrupt.\n\n"
    assert agents.flush(db, "c1") is True and db.message_delivered(message)
    assert db.get_agent("c1").status == ("processing" if working else "idle")


@pytest.mark.parametrize("written, recorded, typed_again, stale", [
    pytest.param("lead", False, True, True, id="lead", marks=pytest.mark.variant(
        "its body never written, the message can't have gone in and must not be lost")),
    pytest.param("body", False, False, True, id="body", marks=pytest.mark.variant(
        "the whole message was there to send, and nothing says whether it was")),
    pytest.param("body", True, True, True, id="body-recorded", marks=pytest.mark.variant(
        "Codex's record of the session shows it never went in")),
    pytest.param("lead", False, True, False, id="no-notify", marks=pytest.mark.variant(
        "an unwritten body goes back to the queue even when no notify arrives")),
])
def test_what_was_written_decides_a_cleared_message_not_an_old_notify(  # noqa: F811
        db, pane, rollout, written, recorded, typed_again, stale):
    message = db.enqueue("c1", "next step", None)

    def person_types():   # which stops the delivery there
        pane.draft, pane.typed_at = pane.draft + "?", pane.typed_at + 100

    pane.after[written] = person_types
    agents.flush(db, "c1")
    assert pane.draft and pane.submitted == [] and not db.message_delivered(message)
    if not recorded:
        for f in Path(os.environ["CODEX_HOME"]).rglob("rollout-*"):
            f.unlink()
    if stale:
        _turn_ends(db, "an old question", LEAD + "next step")
    _person_empties(pane)
    agents.flush(db, "c1")
    assert pane.submitted == [LEAD + "next step"] * typed_again
    assert db.message_delivered(message) is typed_again and db.pending_count("c1") == 0


@pytest.mark.variant("the message must not be typed again when its process ended between Enter and recording it")
def test_a_process_ending_right_after_enter_never_replays_the_message(db, pane, monkeypatch):  # noqa: F811
    message = db.enqueue("c1", "next step", None)

    def stop():
        raise Killed

    pane.after["enter"] = stop
    with monkeypatch.context() as dying:
        dying.setattr(db, "requeue_claimed", lambda *a: None)
        with pytest.raises(Killed):
            agents.flush(db, "c1")
    agents.flush(db, "c1")
    assert pane.submitted == [LEAD + "next step"] and db.message_delivered(message)


@pytest.mark.variant("while it works Codex can draw the message, its turn below it, where the composer was")
def test_a_message_drawn_as_the_running_turn_is_delivered(db, pane):  # noqa: F811
    message = db.enqueue("c1", "next step", None)
    pane.after["enter"] = lambda: setattr(
        pane, "dialog", f"› {LEAD}next step\n\n• Working (3s • esc to interrupt)\n\n{FOOTER}")
    assert agents.flush(db, "c1") is True and db.message_delivered(message)


@pytest.mark.variant("a sent message called back into the composer reads like one never sent")
@pytest.mark.parametrize("earlier_unrecorded", [
    False,
    pytest.param(True, marks=pytest.mark.variant(
        "An identical earlier delivery without a rollout record makes the recalled draft ambiguous")),
])
def test_a_sent_message_called_back_by_the_person_is_not_sent_twice(db, pane, rollout,
                                                                   earlier_unrecorded):  # noqa: F811
    if earlier_unrecorded:
        earlier = db.enqueue("c1", "next step", None)
        db.mark_delivered(earlier)
    _stuck(db, pane)
    rollout(pane.draft)
    pane.typed_at += 300   # they pressed Return, then Up
    assert agents.flush(db, "c1") is False and pane.submitted == []


@pytest.mark.variant("a worker's composer that has not drawn the message yet looks like one that let it go")
def test_a_composer_yet_to_draw_the_message_is_no_receipt(db, pane, monkeypatch):  # noqa: F811
    db.update_agent("c1", mode="assign")
    monkeypatch.setattr(agents, "LEAD_DRAWN_WITHIN", 0.0)
    monkeypatch.setattr(tmux, "capture", Pane().capture)
    message = _stuck(db, pane)
    assert pane.draft == LEAD + "next step" and not db.message_delivered(message)


@pytest.mark.parametrize("mode, body, marker, touched, pressed", [
    pytest.param("interactive", "one two three four five\nsix seven", None, False, True, id="wrapped",
                 marks=pytest.mark.variant("Codex breaks the draft into indented rows; no key was pressed since")),
    pytest.param("interactive", "one two three four five\nsix seven", None, True, False, id="wrapped-touched",
                 marks=pytest.mark.variant("a row break may be the person's own once they pressed a key")),
    pytest.param("assign", "one two three four five\nsix seven", None, True, True, id="wrapped-worker",
                 marks=pytest.mark.variant("nobody watches a worker's pane, so no key can vouch for its draft")),
    pytest.param("interactive", "Would you like to run the following command?\n› 1. Yes, proceed (y)",
                 None, False, True, id="quoted-menu", marks=pytest.mark.variant(
                     "A whole draft quoting a selected menu choice can resume after an ignored Enter")),
    pytest.param("interactive", "x" * 1300, LEAD + "[Pasted Content 1300 chars]", False, False, id="marker",
                 marks=pytest.mark.variant("a collapsed paste doesn't show what Enter would send")),
    pytest.param("assign", "x" * 1300, LEAD + "[Pasted Content 1300 chars]", False, True, id="worker-marker",
                 marks=pytest.mark.variant("an ignored Enter on a worker's collapsed paste blocks its queue")),
])
def test_enter_is_pressed_again_only_on_a_draft_proven_whole(db, pane, mode, body, marker, touched, pressed):  # noqa: F811
    db.update_agent("c1", mode=mode)
    pane.width = 48
    pane.after["body"] = lambda: setattr(pane, "marker", marker)
    message = _stuck(db, pane, body)
    assert not db.message_delivered(message)
    pane.typed_at += 300 if touched else 0
    assert agents.flush(db, "c1") is pressed
    assert len(pane.submitted) == pressed and db.message_delivered(message) is pressed


@pytest.mark.variant("the person's Return pushed out of the rollout's read window by later output: unknown, never resent")
def test_a_send_older_than_the_rollout_window_is_not_typed_again(db, pane, rollout, monkeypatch):  # noqa: F811
    db.enqueue("c1", "next step", None)

    def person_types():   # after the body: brindle withholds its Enter
        pane.draft, pane.typed_at = pane.draft + "?", pane.typed_at + 100

    pane.after["body"] = person_types
    agents.flush(db, "c1")
    assert pane.submitted == []
    rollout(pane.draft)                      # then they pressed Return: Codex took it in
    [path] = Path(os.environ["CODEX_HOME"]).rglob("rollout-*")
    with path.open("a") as f:                # the turn's own output after it
        for _ in range(40):
            f.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "type": "event_msg",
                                "payload": {"type": "agent_message", "message": "x" * 200}}) + "\n")
    monkeypatch.setattr(agents, "_ABSORBED_READ_MAX", 2000)   # their input is now outside the part read
    _person_empties(pane)
    agents.flush(db, "c1")
    assert pane.submitted == []


@pytest.mark.variant("Codex takes the first Enter while the second is being authorized: its evidence must stand")
def test_a_first_enter_taken_during_the_second_keeps_its_record(db, pane, rollout, monkeypatch):  # noqa: F811
    _stuck(db, pane)                         # its Enter recorded, not yet taken in
    record, taken = db.record_pane_delivery, []

    def first_taken(message_id, agent_id, state, **kwargs):
        merged = record(message_id, agent_id, state, **kwargs)
        if json.loads(state).get("entered") and not taken:   # the second attempt's receipt write
            taken.append(pane.draft)
            pane.submitted.append(pane.draft)                  # Codex takes the first Enter now
            pane.draft = ""
        return merged

    monkeypatch.setattr(db, "record_pane_delivery", first_taken)
    agents.flush(db, "c1")
    assert taken and json.loads(db.mark("c1", "pane-delivery"))["entered"]
    monkeypatch.setattr(db, "record_pane_delivery", record)
    agents.flush(db, "c1")
    assert pane.submitted == taken           # never typed a second time


@pytest.mark.variant("the process ends between the body's paste and recording it, and the person sends the draft")
def test_a_body_pasted_but_unrecorded_and_sent_by_hand_is_not_typed_again(db, pane, monkeypatch):  # noqa: F811
    message = db.enqueue("c1", "next step", None)

    def stop():
        raise Killed

    pane.after["body"] = stop
    with monkeypatch.context() as dying:
        dying.setattr(db, "requeue_claimed", lambda *a: None)
        with pytest.raises(Killed):
            agents.flush(db, "c1")
    sent = pane.draft
    assert sent == LEAD + "next step"
    pane.submitted.append(sent)              # the person sends it
    _person_empties(pane)
    for f in Path(os.environ["CODEX_HOME"]).rglob("rollout-*"):
        f.unlink()                           # no rollout to settle it yet
    _turn_ends(db, sent)
    agents.flush(db, "c1")
    assert pane.submitted == [sent] and not db.message_delivered(message)


@pytest.mark.variant("Codex records the person's Return between two looks at its record: the later one decides")
def test_a_send_recorded_between_two_looks_is_credited_once(db, pane, rollout, monkeypatch):  # noqa: F811
    message = db.enqueue("c1", "next step", None)

    def person_types():   # after the body: brindle withholds its Enter
        pane.draft, pane.typed_at = pane.draft + "?", pane.typed_at + 100

    pane.after["body"] = person_types
    agents.flush(db, "c1")
    sent = pane.draft
    pane.submitted.append(sent)              # they press Return
    _person_empties(pane)
    real, looks = agents._recorded_input, []

    def late(*args):
        looks.append(real(*args))
        if len(looks) == 1:
            rollout(sent)                    # appended just after the first look
        return looks[-1]

    monkeypatch.setattr(agents, "_recorded_input", late)
    agents.flush(db, "c1")
    assert pane.submitted == [sent] and db.message_delivered(message)


@pytest.mark.variant("a launch's first brief whose Enter Codex ignores stays undelivered, and the launch is still watched")
def test_a_first_brief_left_in_the_composer_is_not_delivered(db, pane, monkeypatch):  # noqa: F811
    from brindle import launch_health

    verified = []
    monkeypatch.setattr(agents, "_detach", lambda argv: verified.append(argv))
    with db.tx() as c:   # a worker, launched on a task: its start-up is watched
        c.execute("UPDATE agents SET mode='assign', parent_id='c1', task='the first task' WHERE id='c1'")
    launch_health.prepare(db, db.get_agent("c1"), "fp")
    assert db.conn.execute("SELECT 1 FROM launch_health WHERE agent_id='c1'").fetchone()
    message = _stuck(db, pane, "the first task")
    assert "the first task" in pane.draft and pane.submitted == []
    assert not db.message_delivered(message) and any("--verify" in argv for argv in verified)
    assert agents.flush(db, "c1") is True    # its Enter goes in on a later look
    assert db.message_delivered(message)


@pytest.mark.variant("a key pressed while a resumed draft is captured right before Enter: the screen seen may be old")
def test_typing_during_a_resumed_drafts_capture_withholds_enter(db, pane, monkeypatch):  # noqa: F811
    message = _stuck(db, pane)
    real, typed = agents._partial_composer, []

    def typed_during(*args, **kwargs):
        seen = real(*args, **kwargs)
        if sys._getframe(1).f_locals.get("write") and not typed:   # the look right before Enter
            typed.append(True)
            pane.draft, pane.typed_at = pane.draft + "?", pane.typed_at + 100   # reached tmux as it was read
        return seen

    monkeypatch.setattr(agents, "_partial_composer", typed_during)
    agents.flush(db, "c1")
    assert typed and pane.submitted == [] and not db.message_delivered(message)


@pytest.mark.variant("a worker's body not drawn yet when Enter goes: an empty composer after it is no receipt")
def test_a_worker_composer_seen_with_only_the_lead_is_no_receipt(db, pane):  # noqa: F811
    db.update_agent("c1", mode="assign")
    message = db.enqueue("c1", "next step", None)
    pane.after["body"] = lambda: setattr(pane, "draft", LEAD)   # the paste not drawn yet
    agents.flush(db, "c1")
    assert not db.message_delivered(message)
