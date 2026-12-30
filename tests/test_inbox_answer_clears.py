import time

import pytest

from brindle import agents, autopilot, bus, inbox as claude_inbox, inbox_related, mcp_server, tmux, visuals, wake, workspaces
from brindle.daemon import routes_actions, routes_visuals
from brindle.db import Agent, DB
from brindle.service import inbox
from brindle.service.errors import ServiceError


QUESTION = "Which database should the cache use?"
MENU = f"""\
{QUESTION}

❯ 1. Redis
  2. SQLite
  3. Type something.

Enter to select · ↑/↓ to navigate · Esc to cancel
"""


@pytest.mark.parametrize("kind", [
    "question",
    pytest.param("worker_question", marks=pytest.mark.variant("need_user records a worker's question on its supervisor")),
    pytest.param("worker_replaced_question", marks=pytest.mark.variant("a new asker takes over the same question when the original worker has closed")),
    pytest.param("worker_pane_failure", marks=pytest.mark.variant("a failed pane write must leave a queued copy for the asker")),
    pytest.param("menu", marks=pytest.mark.variant("a pane read can see the old menu after its answer was typed")),
    pytest.param("visual", marks=pytest.mark.variant("an answered visual can uncover the question it represented")),
    pytest.param("visual_dismissed", marks=pytest.mark.variant(
        "Inbox Done on a linked visual must hide the underlying question as well as the visual")),
    pytest.param("visual_new_question", marks=pytest.mark.variant("an older visual must leave a replacement question visible and open")),
    pytest.param("visual_unrelated", marks=pytest.mark.variant("an independent visual must leave a question that predates it open")),
    pytest.param("visual_legacy", marks=pytest.mark.variant("a persisted visual without a binding still answers an exact match")),
    pytest.param("visual_legacy_revised", marks=pytest.mark.variant("a revision must retain the legacy binding even if it rephrases the question")),
    pytest.param("visual_legacy_pruned", marks=pytest.mark.variant("an already-pruned legacy ask can be proven older by its reminder")),
    pytest.param("visual_legacy_delayed_reminder", marks=pytest.mark.variant("an already-pruned ask with an ambiguous reminder stays open")),
    pytest.param("visual_legacy_prune_transition", marks=pytest.mark.variant("pruning must retain the original ask time from an old event")),
    pytest.param("visual_legacy_newer", marks=pytest.mark.variant("the legacy exact match must ignore a later identical question")),
])
def test_inbox_answer_delivers_and_clears_the_question(db, repo, monkeypatch, distinct_clock, kind):
    # Whole items are compared across reads: a busy machine must not cut one read's lookup of related work short.
    monkeypatch.setattr(inbox_related, "_BUDGET", 60)
    monkeypatch.setattr(inbox_related, "_SEARCH_BUDGET", 60)
    ws = workspaces.create(db, str(repo), "feat/inbox-answer").workspace
    agent = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%boss", None, time.time())
    db.add_agent(agent)
    db.add_autopilot(agent.id)
    if kind != "question" and kind != "menu":
        worker = Agent("worker", ws.id, "developer", "shell" if kind == "worker_pane_failure" else "claude",
                       agent.id, "assign", "idle",
                       "%worker", None, time.time())
        db.add_agent(worker)
    monkeypatch.setattr(tmux, "window_alive", lambda *args, **kwargs: True)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(claude_inbox, "usable", lambda agent: agent.provider == "claude")
    delivered = []
    during_delivery = []

    def deliver(recipient, text, *, sender):
        if kind == "visual":
            during_delivery.append([item.kind for item in cards()])
        delivered.append((recipient.id, text))
        return True

    monkeypatch.setattr(claude_inbox, "send", deliver)

    panes = {agent.tmux_window: True}

    def cards(database=db, snapshot=None):
        return [item for item in inbox.items(database, str(repo), panes=panes, snapshot_rows=snapshot)
                if item.agent_id == agent.id and item.kind in ("question", "waiting", "visual")]

    ref = None
    if kind in ("worker_question", "worker_pane_failure", "worker_replaced_question"):
        monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
        mcp_server.need_user(QUESTION)
        if kind == "worker_replaced_question":
            [old_card] = cards()
            db.update_agent(worker.id, status="done")
            assert autopilot.repeated_inbox_question(db, agent.id, QUESTION) is None
            worker = Agent("replacement", ws.id, "developer", "claude", agent.id, "assign", "idle", "%replacement",
                           None, time.time())
            db.add_agent(worker)
            monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
            response = mcp_server.need_user(QUESTION)
            [replacement] = cards()
            assert replacement.request_id != old_card.request_id
            assert f"{agent.id}:{replacement.request_id}" in response
    elif kind in ("visual", "visual_dismissed"):
        monkeypatch.setenv("BRINDLE_AGENT_ID", agent.id)
        reply = mcp_server.need_user(QUESTION)
        [question_card] = cards()
        ref = f"{agent.id}:{question_card.request_id}"
        assert ref in reply
    elif kind == "visual_unrelated":
        autopilot.need_user(db, agent.id, "Which port should we use?", ask=True)
    elif kind in ("visual_legacy_pruned", "visual_legacy_delayed_reminder", "visual_legacy_prune_transition"):
        legacy_asked_at = time.time()
        db.update_autopilot(agent.id, state="blocked", note=QUESTION, question=QUESTION, nudged_time=legacy_asked_at)
        bus.publish_agent(db, "autopilot.need_user", agent.id, question=QUESTION, ask=True)
    else:
        ref = autopilot.need_user(db, agent.id, QUESTION, ask=True)
    if kind == "menu":
        db.set_status(agent.id, "waiting")
        screen = [MENU]
        monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: screen[0])
        keys = []
        monkeypatch.setattr(tmux, "send_keys", lambda target, key, **kwargs: keys.append((target, key)))
        snapshot = inbox.view.snapshot(db, str(repo), panes=panes)
        [card] = cards(snapshot=snapshot)
        routes_actions.inbox_action(db, {"id": card.agent_id, "action": "choose"},
                                    {"token": card.request_id, "choice": "2"})
        assert keys == [(agent.tmux_window, "2")]
        screen[0] = MENU.replace("❯ 1. Redis\n  2. SQLite", "  1. Redis\n❯ 2. SQLite")
        agents.screen_status(db, db.get_agent(agent.id), samples=1)
        assert cards(snapshot=snapshot) == []
    else:
        if kind.startswith("visual"):
            retains_question = kind in ("visual_unrelated", "visual_new_question", "visual_legacy_newer",
                                        "visual_legacy_delayed_reminder")
            monkeypatch.setenv("BRINDLE_VISUALS", "1")
            monkeypatch.setattr("brindle.visual_offers.consume", lambda *args: None)
            options = [{"id": "sqlite", "label": "SQLite"}, {"id": "redis", "label": "Redis"}]
            visual_question = QUESTION if kind.startswith("visual_legacy") else "Pick a cache backend"
            if kind in ("visual", "visual_dismissed"):
                monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
                mcp_server.publish_visual("Cache", "<p>Choose a database.</p>", visual_question, options,
                                          question_ref=ref)
                [published] = cards()
                visual = visuals.get(db, published.visual_id)
                assert published.created_at == int(visual["updated_at"])
                assert published.visual_has_choice is True
                if kind == "visual_dismissed":
                    inbox.dismiss_item(db, published.to_json())
                    assert cards() == []
                    notified = db.conn.execute("SELECT agent_id FROM inbox WHERE body LIKE '%without answering%'").fetchall()
                    assert {row["agent_id"] for row in notified} == {agent.id, worker.id}
                    replacement = autopilot.need_user(db, agent.id, QUESTION, ask=True)
                    assert replacement and replacement != ref
                    revised = visuals.publish(db, worker, "Cache", "<p>Choose a database.</p>", visual_question, options,
                                              visual_id=visual["id"], question_ref=replacement)
                    [replacement_card] = cards()
                    assert (replacement_card.visual_id, replacement_card.visual_rev) == (revised["id"], revised["rev"])
                    assert replacement_card.request_id != published.request_id
                    inbox.dismiss_item(db, replacement_card.to_json())
                    next_ref = autopilot.need_user(db, agent.id, "Which port should we use?", ask=True)
                    fresh = visuals.publish(db, worker, "Port", "<p>Choose a port.</p>", "Which port?", options,
                                            question_ref=next_ref)
                    assert [item.visual_id for item in cards()] == [fresh["id"]]
                    return
                visuals.publish(db, worker, "Cache", "<p>Choose a database.</p>", visual_question, options,
                                question_ref=ref)
                assert cards() == [published]
            else:
                link = {"question_ref": ref} if kind == "visual_new_question" else {}
                with monkeypatch.context() as clock:
                    if kind == "visual_legacy_delayed_reminder":
                        clock.setattr(time, "time", lambda: legacy_asked_at + 5 * 60)
                    visual = visuals.publish(db, worker, "Cache", "<p>Choose a database.</p>", visual_question, options, **link)
            if kind.startswith("visual_legacy"):
                db.conn.execute("DELETE FROM inbox_visual_questions WHERE visual_id=?", (visual["id"],))
                if kind == "visual_legacy_revised":
                    reminder_at = visual["updated_at"] + 2 * autopilot.QUESTION_REMINDER_DELAY
                    assert bus.prune(db, now=reminder_at + bus.RETENTION_SECONDS) > 0
                    db.update_autopilot(agent.id, nudged_time=-reminder_at)
                if kind in ("visual_legacy_pruned", "visual_legacy_delayed_reminder"):
                    # Only the reminder time survives from the old engine.
                    reminder_at = (legacy_asked_at + 3 * 60 * 60 if kind == "visual_legacy_delayed_reminder"
                                   else visual["updated_at"] + autopilot.QUESTION_REMINDER_DELAY)
                    assert bus.prune(db, now=reminder_at + bus.RETENTION_SECONDS) > 0
                    db.conn.execute("UPDATE autopilot SET nudged_time=? WHERE root_id=?", (-reminder_at, agent.id))
                if kind == "visual_legacy_prune_transition":
                    reminder_at = visual["updated_at"] + 2 * autopilot.QUESTION_REMINDER_DELAY
                    db.conn.execute("UPDATE autopilot SET nudged_time=? WHERE root_id=?", (-reminder_at, agent.id))
                    assert bus.prune(db, now=reminder_at + bus.RETENTION_SECONDS) > 0
                if kind != "visual_legacy_delayed_reminder":
                    assert [item.kind for item in cards()] == ["visual"]
            if kind == "visual_legacy_revised":
                visual = visuals.publish(db, worker, "Cache", "<p>Choose one.</p>", "Pick a cache backend", options,
                                         visual_id=visual["id"])
            if kind == "visual_new_question":
                autopilot.need_user(db, agent.id, "Which port should we use?", ask=True)
                with pytest.raises(ServiceError) as exc:
                    visuals.publish(db, worker, "Cache", "<p>Choose one.</p>", visual_question, options,
                                    visual_id=visual["id"], question_ref=ref)
                assert exc.value.http_status == 409
            if kind == "visual_legacy_newer":
                autopilot.answered(db, agent.id)
                asked_at = time.time()
                db.update_autopilot(agent.id, state="blocked", note=QUESTION, question=QUESTION, nudged_time=asked_at)
                reminder_at = asked_at + autopilot.QUESTION_REMINDER_DELAY
                bus.prune(db, now=reminder_at + bus.RETENTION_SECONDS)
                db.conn.execute("UPDATE autopilot SET nudged_time=? WHERE root_id=?", (-reminder_at, agent.id))
            if retains_question:
                questions = [item for item in cards() if item.kind == "question"]
                assert len(questions) == 1
                [replacement] = questions
                [card] = [item for item in cards() if item.kind == "visual"]
            else:
                [card] = cards()
            routes_visuals.answer(db, {"id": card.visual_id}, {"rev": visual["rev"], "option": "sqlite"})
            assert {recipient for recipient, message in delivered if "sqlite" in message} == {agent.id, worker.id}
            if kind == "visual":
                assert during_delivery == [["visual"], ["visual"]]
                fresh_ref = autopilot.need_user(db, agent.id, QUESTION, ask=True)
                fresh = visuals.publish(db, worker, "Cache", "<p>Choose a database.</p>", visual_question, options,
                                        question_ref=fresh_ref)
                assert fresh["id"] != visual["id"]
                assert visuals.get(db, visual["id"])["answer"]["option"] == "sqlite"
                assert [item.visual_id for item in cards()] == [fresh["id"]]
                return
            if retains_question:
                assert cards() == [replacement]
                return
        else:
            snapshot = inbox.view.snapshot(db, str(repo), panes=panes)
            [card] = cards(snapshot=snapshot)
            route = {"id": card.agent_id, "action": "answer"}
            body = {"text": "SQLite", "request_id": card.request_id}
            if kind == "worker_pane_failure":
                writes = []
                monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs: "")

                def paste(target, text, **kwargs):
                    writes.append((target, text))
                    if len(writes) == 1:
                        raise tmux.TmuxError("pane unavailable")

                monkeypatch.setattr(tmux, "paste", paste)
            routes_actions.inbox_action(db, route, body)
            if kind == "worker_pane_failure":
                assert writes == [(worker.tmux_window, "SQLite")]
                receiving = DB(db.path)
                try:
                    assert receiving.pending_count(worker.id) == 1
                    assert agents.flush(receiving, worker.id)
                finally:
                    receiving.conn.close()
                assert writes == [(worker.tmux_window, "SQLite")] * 2
                assert db.pending_count(worker.id) == 0
                assert delivered == [(agent.id, "SQLite")]
            recipients = {agent.id, worker.id} if kind in ("worker_question", "worker_replaced_question") else {agent.id}
            assert set(delivered) == {(recipient, "SQLite") for recipient in recipients}
            assert cards(snapshot=snapshot) == []

    assert cards() == []
    reopened = DB(db.path)
    try:
        assert cards(reopened) == []
        if kind == "question":
            assert autopilot.need_user(reopened, agent.id, QUESTION, ask=True)
            [reasked] = cards(reopened)
            assert reasked.request_id != card.request_id
            reopened.update_autopilot(agent.id, goal="Deploy the next service")
            assert autopilot.need_user(reopened, agent.id, QUESTION, ask=True)
            autopilot.need_user(reopened, agent.id, "Which queue should we use?", ask=True)
            autopilot.need_user(reopened, agent.id, "Which port should we use?", ask=True)
            autopilot.need_user(reopened, agent.id, "Which queue should we use?", ask=True)
            assert [item.detail for item in cards(reopened)] == ["Which queue should we use?"]
            long_question = "Deployment considerations. " * 25
            first_ref = autopilot.need_user(reopened, agent.id, long_question + "First region?", ask=True)
            second_ref = autopilot.need_user(reopened, agent.id, long_question + "Second region?", ask=True)
            assert first_ref and second_ref and first_ref != second_ref
        elif kind == "worker_question":
            assert autopilot.need_user(reopened, agent.id, QUESTION, ask=True, asked_by=worker.id)
            [reasked] = cards(reopened)
            assert reasked.request_id != card.request_id
    finally:
        reopened.conn.close()

    if kind == "menu":
        screen[0] = MENU.replace("cache", "queue")
        agents.screen_status(db, db.get_agent(agent.id), samples=1)
    else:
        autopilot.need_user(db, agent.id, "Which region should we use?", ask=True)
    [next_card] = cards()
    assert next_card.request_id != card.request_id
    if kind == "question":
        with pytest.raises(ServiceError) as exc:
            routes_actions.inbox_action(db, route, body)
        assert exc.value.http_status == 409
        assert delivered == [(agent.id, "SQLite")]
        assert cards() == [next_card]
