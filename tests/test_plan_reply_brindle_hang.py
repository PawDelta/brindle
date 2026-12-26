import asyncio
import json
import time
from contextlib import closing
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from brindle import agents, antigravity, mcp_server, mcp_stdio, tmux
from brindle.daemon.app import build_app
from brindle.pro import doc_questions, shared_docs
from brindle.pro.analysis_docs import Refused
from brindle.pro.auth import TransportError
from brindle.service.errors import ServiceError
from test_plans import session  # noqa: F401
from test_mcp_stdio_pipes import _line, _talk, pipes  # noqa: F401
from test_shared_question_replay import asker, Website  # noqa: F401
from test_shared_reader import AUTH, DOC, ROUTE, SECTION, TOKEN, backend, lib, pro_env, signing_key  # noqa: F401


@pytest.mark.parametrize("outcome", [
    "unavailable",
    pytest.param("answered", marks=pytest.mark.variant("the author's own follow-up reaches their running supervisor and is answered")),
    "teammate",
    pytest.param("disconnect", marks=pytest.mark.variant("a blocked response cancelled by the client launches no supervisor")),
])
def test_library_plan_follow_up_finishes_in_the_same_thread(db, lib, session, monkeypatch, outcome):
    teammate = outcome == "teammate"
    answered = outcome in ("answered", "teammate")
    if not teammate:
        lib.author = "user_1"
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Please review this."}, {})
    lib.comment({"rev": 1, "parent": 1, "text": "See the diagram.", "from_supervisor": True}, {})
    lib.comment({"rev": 1, "parent": 1, "text": "I checked the plan."}, {})
    lib.comment({"rev": 1, "parent": 1, "text": "The diagram looks blank."}, {})
    if teammate:
        lib.threads[0]["author"] = lib.author
        lib.threads[0]["replies"][0]["author"] = lib.author
    monkeypatch.setattr("brindle.service.sessions.default_provider", lambda _: None)
    other, _ = session
    doc_questions.remember_session(db, other, owner=lib.author if teammate else "other-account")
    own = replace(other, id="own-supervisor")
    if answered:
        db.add_agent(own)
        doc_questions.remember_session(db, own, owner="user_1")
    repo = db.get_workspace(other.workspace_id).repo_root
    daemon = build_app(TOKEN)

    async def transport(scope, receive, send):
        if scope.get("method") != "POST":
            await daemon(scope, receive, send)
            return
        complete = False
        disconnected = asyncio.Event()

        async def client_receive():
            nonlocal complete
            if complete and outcome == "disconnect":
                await disconnected.wait()
                return {"type": "http.disconnect"}
            message = await receive()
            complete = message["type"] == "http.request" and not message.get("more_body")
            return message

        async def client_send(message):
            if message["type"] == "http.response.body":
                assert not db.conn.execute("SELECT 1 FROM doc_questions").fetchone()
                if outcome == "disconnect":
                    disconnected.set()
                    await asyncio.wait_for(asyncio.Future(), 2)
            await send(message)

        await daemon(scope, client_receive, client_send)

    text = "@brindle I can't see this"
    with TestClient(transport, headers=AUTH) as client:
        response = client.post(f"{ROUTE}/comments", json={
            "rev": 1, "parent": 1, "text": text, "question": True, "repo": repo,
        })
        assert response.status_code == 200
        assignment = db.conn.execute("SELECT thread_id, owner, agent_id, state FROM doc_questions").fetchone()
        assert db.pending_count(other.id) == 0
        if outcome == "disconnect":
            assert assignment is None
            assert lib.threads[0]["replies"][-1]["text"] == text
            return
        thread, = response.json()["threads"]
        question = thread["replies"][-1]
        assert assignment is not None
        assert (assignment["thread_id"], assignment["owner"]) == (question["id"], "user_1")
        if answered:
            assert (assignment["agent_id"], assignment["state"]) == (own.id, "sent")
            assert db.pending_count(own.id) == 1
            if teammate:
                assert question["question"] is True
                pending, = client.get(ROUTE).json()["threads"]
                assert pending["replies"][-1]["question"] is True
            assert doc_questions.dispatch(db, DOC, question["id"], repo_root=repo)["state"] == "sent"
            assert db.pending_count(own.id) == 1
            with pytest.raises(ServiceError):
                doc_questions.reply(db, other, DOC, question["id"], "Another account's answer")
            answer = "The diagram is in the summary."
            doc_questions.reply(db, own, DOC, question["id"], answer)
        else:
            assert (assignment["agent_id"], assignment["state"]) == (None, "unavailable")
            answer = doc_questions.UNAVAILABLE
        reloaded, = client.get(ROUTE).json()["threads"]
        assert reloaded["replies"][-2]["id"] == question["id"]
        assert reloaded["replies"][-1]["text"] == answer
        assert reloaded["replies"][-1]["from_supervisor"] is answered
        if teammate:
            assert not reloaded["replies"][-2].get("question")


@pytest.fixture
def assigned_helper(db, lib, asker, monkeypatch, request):
    mode = getattr(request, "param", "doc_question")
    db.update_agent(asker.id, mode=mode, headless=0)
    helper = db.get_agent(asker.id)
    monkeypatch.setattr(agents, "hand_over_system_message", lambda *_: None)
    if mode == "doc_question":
        monkeypatch.setattr(doc_questions, "_start", lambda *_: helper)
        doc_questions.reply_tool_listed(helper)
    else:
        monkeypatch.setattr(agents, "pulls_messages", lambda *_: True)
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Why these workers?", "question": True}, {})
    question = lib.threads[-1]
    thread = question["id"]

    repo = db.get_workspace(helper.workspace_id).repo_root
    assignment = doc_questions.dispatch(db, DOC, thread, repo_root=repo)
    assert assignment == {"agent_id": helper.id, "state": "sent"}
    if getattr(request, "param", None) == "doc_question":
        first = agents._stop_decision(db, helper, {})
        assert first and first["decision"] == "block" and DOC in first["reason"]
    else:
        assert db.pop_pending(helper.id)
    return helper, question


@pytest.mark.parametrize("assigned_helper", [
    pytest.param("doc_question", marks=pytest.mark.variant(
        "a helper that answers only in chat gets exactly one reminder, then one failure reply")),
    pytest.param("interactive", marks=pytest.mark.variant("the asker's live supervisor must settle its own question")),
], indirect=True)
def test_unposted_answer_gets_one_reminder_and_a_thread_reply(db, lib, assigned_helper):
    helper, question = assigned_helper
    thread = question["id"]
    if helper.mode == "interactive":
        # Only the notice was taken. A capped Stop must leave the unread
        # question alone, and the Stop of the turn waiting on work must too.
        assert db.unread_count(helper.id)
        agents._stop_decision(db, helper, {"stop_hook_active": True})
        assert not db.pending_count(helper.id)
        assert db.read_held(helper.id)
        agents._stop_decision(db, helper, {"stop_hook_active": True, "background_tasks": [{"id": "bg"}]})
        assert not db.pending_count(helper.id)
        db.clear_agent_wait(helper.id, kind="background")
        db.set_status(helper.id, "processing")
        helper = db.get_agent(helper.id)
    assert agents._stop_decision(db, helper, {"stop_hook_active": True}) is None
    reminder = db.pop_pending(helper.id)
    assert reminder and DOC in reminder.body and str(thread) in reminder.body
    # The helper ended its turn with plain chat output. It gets one chance
    # to post that answer, through the same tool that owns the assignment.
    assert not question["replies"]
    if helper.mode == "interactive":
        db.set_status(helper.id, "waiting")
        waiting = db.get_agent(helper.id)
        agents._stop_decision(db, waiting, {"stop_hook_active": True})
        assert doc_questions.dispatch(db, DOC, thread)["state"] == "reminded"
        db.set_status(helper.id, "processing")
        helper = db.get_agent(helper.id)
    reminder = agents._stop_decision(db, helper, {"stop_hook_active": True})
    assert reminder is None
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1
    assert doc_questions.dispatch(db, DOC, thread)["state"] == "unavailable"
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1


@pytest.mark.parametrize("assigned_helper", ["doc_question"], indirect=True)
@pytest.mark.parametrize("provider", [
    pytest.param("claude", marks=pytest.mark.variant("the reminder was queued just after this Stop looked for mail")),
    pytest.param("antigravity", marks=pytest.mark.variant("its Stop must type the linked reminder, not a copy of it")),
])
def test_reminder_continues_the_same_stop(db, lib, assigned_helper, monkeypatch, provider):
    helper, question = assigned_helper
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    db.update_agent(helper.id, provider=provider)
    sent, typed = [], []

    def deliver(db, agent_id):
        message = db.pop_pending(agent_id)
        sent.append(message.body)
        typed.append(message.id)
        return True

    monkeypatch.setattr(agents, "flush", deliver)
    monkeypatch.setattr(antigravity, "_flush_soon", lambda agent_id: agents.flush(db, agent_id))

    def stop():
        if provider == "antigravity":
            antigravity.handle_hook(db, helper.id, "agy-stop", {})
        elif decision := agents._stop_decision(db, db.get_agent(helper.id), {"stop_hook_active": bool(sent)}):
            assert decision["decision"] == "block"
            sent.append(decision["reason"])

    stop()
    reminder, = sent
    linked = db.conn.execute("SELECT message_id FROM doc_questions WHERE agent_id=?", (helper.id,)).fetchone()[0]
    assert typed == ([linked] if provider == "antigravity" else [])
    assert DOC in reminder and str(question["id"]) in reminder
    assert db.pending_count(helper.id) == 0
    assert not question["replies"]
    doc_questions.turn_ended(db, db.get_agent(helper.id), ended_at=now - 1)
    assert doc_questions.dispatch(db, DOC, question["id"])["state"] == "reminded"
    now += 1
    stop()
    assert sent == [reminder]
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    failure, = question["replies"]
    assert not failure["from_supervisor"]


@pytest.mark.parametrize("lists_tools", [
    True,
    pytest.param(False, marks=pytest.mark.variant("an unready helper must eventually settle without seeing the question")),
])
def test_question_waits_for_the_reply_tool(db, lib, asker, monkeypatch, pipes, lists_tools):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    db.update_agent(asker.id, mode="doc_question", headless=0)
    helper = db.get_agent(asker.id)
    monkeypatch.setattr(doc_questions, "_start", lambda *_: helper)
    monkeypatch.setattr(agents, "hand_over_system_message", lambda *_: None)
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Why these workers?", "question": True}, {})
    question = lib.threads[-1]
    doc_questions.dispatch(db, DOC, question["id"])
    assert agents._stop_decision(db, helper, {}) is None

    # Another daemon sees the same assignment on disk before any tool list.
    recovered = agents.DB()
    with closing(recovered.conn):
        shared_docs.sync_open(recovered)
        doc_questions.dispatch(recovered, DOC, question["id"])
        assert recovered.pending_count(helper.id) == 0
        assert not question["replies"]

    to_server, to_client, from_client, from_server = pipes
    conn = mcp_stdio.Connection(to_server, to_client, wants_reload=lambda _: False, replace=lambda: False)
    responses = []
    write = conn._write

    async def write_response(data):
        if json.loads(data).get("id") == 1:
            assert db.pending_count(helper.id) == 0
        await write(data)

    monkeypatch.setattr(conn, "_write", write_response)

    def client():
        with open(from_server, "rb") as replies, open(from_client, "wb", buffering=0) as requests:
            requests.write(_line(id=0, method="initialize", params={
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
            }))
            responses.append(replies.readline())
            requests.write(_line(method="notifications/initialized"))
            if lists_tools:
                for request_id in (1, 2):
                    requests.write(_line(id=request_id, method="tools/list"))
                    responses.append(replies.readline())

    _talk(conn, mcp_server._run_server, client)
    mcp_stdio.drain_settlements()
    if lists_tools:
        for response in responses[1:]:
            assert "reply_doc_question" in {tool["name"] for tool in json.loads(response)["result"]["tools"]}
        assert db.pending_count(helper.id) == 1
        assert agents._stop_decision(db, helper, {})["decision"] == "block"
        assert doc_questions.reply(db, helper, DOC, question["id"], "They own the design.")
    else:
        now += 120      # a slow start that a provider still allows
        shared_docs.sync_open(db)
        assert not question["replies"]
        now += 120
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert db.pending_count(helper.id) == 0
    reply, = question["replies"]
    assert reply["from_supervisor"] is lists_tools


@pytest.mark.parametrize("provider,busy,idle", [
    pytest.param("opencode", "ctrl+p commands    esc interrupt", "ctrl+p commands",
                 marks=pytest.mark.variant("a lost Stop event leaves the pane as the only sign the turn ended")),
    pytest.param("claude", "Enter to confirm\n\n✳ Thinking…", "❯ \n? for shortcuts",
                 marks=pytest.mark.variant("a live spinner wins over quoted dialog text")),
    pytest.param("codex", "› \n90% context left · esc to \x1b[1minterrupt\x1b[0m", "› \n90% context left",
                 marks=pytest.mark.variant("terminal styling can split the Codex busy indicator")),
])
def test_unposted_answer_with_a_missed_hook(db, lib, assigned_helper, monkeypatch, provider, busy, idle):
    helper, question = assigned_helper
    db.update_agent(helper.id, headless=0, provider=provider, status="processing")
    screen = busy
    monkeypatch.setattr(agents, "owns_pane", lambda *_: True)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: screen)
    shared_docs.sync_open(db)
    assert not question["replies"] and not db.pending_count(helper.id)
    shared_docs.sync_open(db)
    assert not question["replies"] and not db.pending_count(helper.id)

    screen = idle
    shared_docs.sync_open(db)
    assert not db.pending_count(helper.id)
    screen = busy
    shared_docs.sync_open(db)
    screen = idle
    shared_docs.sync_open(db)
    assert not db.pending_count(helper.id)
    shared_docs.sync_open(db)
    assert db.pop_pending(helper.id)
    # The second turn ends without a hook either.
    shared_docs.sync_open(db)
    assert not question["replies"]
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1
    assert doc_questions.dispatch(db, DOC, question["id"])["state"] == "unavailable"


@pytest.mark.parametrize("legacy", [
    pytest.param(False, marks=pytest.mark.variant("an unresolved delivery must not strand its question")),
    pytest.param(True, marks=pytest.mark.variant("an older assignment must find the unresolved message without its ID")),
])
def test_unposted_answer_after_unresolved_interactive_delivery(db, lib, asker, monkeypatch, legacy):
    db.update_agent(asker.id, headless=0, provider="antigravity")
    monkeypatch.setattr(agents, "pulls_messages", lambda *_: False)
    monkeypatch.setattr(agents, "hand_over_system_message", lambda *_: None)
    monkeypatch.setattr(agents, "owns_pane", lambda *_: True)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "? for shortcuts")
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Why these workers?", "question": True}, {})
    question = lib.threads[-1]
    repo = db.get_workspace(asker.workspace_id).repo_root
    assert doc_questions.dispatch(db, DOC, question["id"], repo_root=repo)["agent_id"] == asker.id
    message = db.pop_pending(asker.id)
    assert message
    db.retain_unresolved(message.id, asker.id)
    if legacy:
        db.conn.execute("UPDATE doc_questions SET message_id=NULL")
    db.set_status(asker.id, "processing")
    db.set_status(asker.id, "idle")
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert db.pop_pending(asker.id)
    db.set_status(asker.id, "processing")
    db.set_status(asker.id, "idle")
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1


@pytest.mark.parametrize("assigned_helper", ["interactive"], indirect=True)
def test_unposted_answer_leaves_background_work_alone_until_cancelled(db, lib, assigned_helper, monkeypatch):
    helper, question = assigned_helper
    assert db.read_held(helper.id)
    monkeypatch.setattr(agents, "waiting_state_enabled", lambda *_: False)
    monkeypatch.setattr(agents, "owns_pane", lambda *_: True)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts")
    db.set_status(helper.id, "processing")
    agents._stop_decision(db, db.get_agent(helper.id), {"background_tasks": [{"id": "bg", "status": "running"}]})
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert not db.pending_count(helper.id) and not question["replies"]

    db.set_status(helper.id, "processing")
    agents._stop_decision(db, db.get_agent(helper.id), {"background_tasks": [], agents.TURN_ABORTED: True})
    shared_docs.sync_open(db)
    assert not db.pending_count(helper.id) and len(question["replies"]) == 1


@pytest.mark.parametrize("event", [
    pytest.param("failed_turn", marks=pytest.mark.variant("a failed turn leaves a different question queued for delivery")),
    pytest.param("pane_reassigned", marks=pytest.mark.variant("a helper whose pane was taken cannot receive queued questions")),
    pytest.param("blocking_prompt", marks=pytest.mark.variant("a helper stuck on an approval cannot receive queued questions")),
])
def test_a_failed_helper_turn_leaves_queued_questions_for_the_next_turn(db, lib, assigned_helper, monkeypatch, event):
    helper, delivered = assigned_helper
    lib.comment({"rev": 1, "anchor": SECTION, "text": "What's next?", "question": True}, {})
    queued = lib.threads[-1]
    assert doc_questions.dispatch(db, DOC, queued["id"])["agent_id"] == helper.id

    if event == "failed_turn":
        doc_questions.turn_ended(db, helper, failed=True)
    else:
        monkeypatch.setattr(agents, "owns_pane", lambda *_: event != "pane_reassigned")
        monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "Do you want to proceed?\n ❯ 1. Yes\n   4. No\n\n Esc to cancel\n")
        shared_docs.sync_open(db)
        assert not queued["replies"]
    shared_docs.sync_open(db)
    failure, = delivered["replies"]
    assert not failure["from_supervisor"]
    if event != "failed_turn":
        failure, = queued["replies"]
        assert not failure["from_supervisor"]
        return
    assert not queued["replies"]

    assert db.pop_pending(helper.id)
    assert doc_questions.reply(db, helper, DOC, queued["id"], "Start with the diagram.")
    shared_docs.sync_open(db)
    answer, = queued["replies"]
    assert answer["from_supervisor"]
    assert len(delivered["replies"]) == 1


@pytest.mark.parametrize("keyed", [
    pytest.param(True, marks=pytest.mark.variant("a late answer races the failure reply, and only one may post")),
    pytest.param(False, marks=pytest.mark.variant("an older Library confirms the lost write from its visible replies")),
])
def test_unposted_answer_recovers_a_lost_failure_response(db, lib, assigned_helper, monkeypatch, keyed):
    helper, question = assigned_helper
    website = Website(lib, keyed=keyed)
    path = f"POST {shared_docs._path(DOC, '/comments')}"

    def write(form, headers):
        with pytest.raises(ServiceError):
            doc_questions.reply(db, helper, DOC, question["id"], "A late answer.")
        return website.comment(form, headers)

    lib.calls.routes[path] = write
    website.lose = 1
    monkeypatch.setattr(agents, "is_alive", lambda *_: False)
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1
    assert doc_questions.dispatch(db, DOC, question["id"])["state"] != "unavailable"
    shared_docs.sync_open(db)
    assert len(question["replies"]) == 1
    assert doc_questions.dispatch(db, DOC, question["id"])["state"] == "unavailable"


@pytest.mark.parametrize("refusal", [
    pytest.param(None, marks=pytest.mark.variant("an answer claimed before an outage survives the helper's exit")),
    pytest.param((422, {"error": "invalid_request"}),
                 marks=pytest.mark.variant("a rejected answer payload gives way to a short failure reply")),
    pytest.param((403, {}), marks=pytest.mark.variant("an uncorrected markup refusal gives way to a short failure reply")),
])
def test_a_claimed_answer_is_settled_even_if_the_helper_dies(db, lib, assigned_helper, monkeypatch, refusal):
    helper, question = assigned_helper
    website = Website(lib)
    outage = refusal is None
    if outage:
        website.lose, website.arrives = 1, False
    else:
        path = f"POST {shared_docs._path(DOC, '/comments')}"
        lib.calls.routes[path] = lambda form, headers: (
            refusal if form["from_supervisor"] else website.comment(form, headers))
    with pytest.raises(TransportError if outage else Refused):
        doc_questions.reply(db, helper, DOC, question["id"], "<svg>The answer.</svg>")
    assert not question["replies"]

    monkeypatch.setattr(agents, "is_alive", lambda *_: False)
    shared_docs.sync_open(db)
    reply, = question["replies"]
    assert reply["from_supervisor"] is outage
    assert doc_questions.dispatch(db, DOC, question["id"])["state"] == ("answered" if outage else "unavailable")


def test_a_deleted_question_is_removed_from_the_posting_queue(db, lib, assigned_helper, monkeypatch):
    _, question = assigned_helper
    lib.threads.remove(question)
    monkeypatch.setattr(agents, "is_alive", lambda *_: False)
    shared_docs.sync_open(db)
    assert doc_questions._assignment(db, DOC, question["id"], "user_1")["state"] == "unavailable"


@pytest.mark.parametrize("status,response,replaceable", [
    pytest.param(413, {"error": "too_large"}, True, id="size",
                 marks=pytest.mark.variant("a refused answer must hand the question back so a shorter one can post")),
    pytest.param(403, {}, True, id="firewall",
                 marks=pytest.mark.variant("a markup refusal lets the supervisor replace its answer")),
    pytest.param(403, {"error": "policy_denied"}, False, id="library",
                 marks=pytest.mark.variant("a Library policy denial keeps the existing answer claim")),
])
def test_a_supervisor_can_replace_a_refused_payload(db, lib, assigned_helper, status, response, replaceable):
    helper, question = assigned_helper
    website = Website(lib)
    path = f"POST {shared_docs._path(DOC, '/comments')}"
    original = "<svg>The diagram.</svg>"
    lib.calls.routes[path] = lambda form, headers: (
        (status, response) if form["text"] == original else website.comment(form, headers))
    with pytest.raises(Refused) as refused:
        doc_questions.reply(db, helper, DOC, question["id"], original)
    if status == 403 and not response:
        assert refused.value.status == 422
    else:
        assert refused.value.status == status
    if not replaceable:
        with pytest.raises(ServiceError):
            doc_questions.reply(db, helper, DOC, question["id"], "Short answer.")
        assert not question["replies"]
        return
    assert doc_questions.reply(db, helper, DOC, question["id"], "Short answer.")
    reply, = question["replies"]
    assert reply["text"] == "Short answer."


@pytest.mark.variant("a keyed sibling posting must not hide a payload refusal from its supervisor")
def test_keyed_reply_refusal_reaches_the_supervisor_during_a_sibling_post(db, lib, assigned_helper):
    helper, thread = assigned_helper
    website = Website(lib)
    lib.comment({"rev": 1, "parent": thread["id"], "text": "What ships next?"}, {})
    follow_up = thread["replies"][-1]["id"]
    assert doc_questions.dispatch(db, DOC, follow_up)["agent_id"] == helper.id
    assert db.pop_pending(helper.id)

    def write(form, headers):
        if form["text"] == "<svg>Diagram</svg>":
            return 403, {}
        if form["text"] == "First answer.":
            with pytest.raises(Refused) as refused:
                doc_questions.reply(db, helper, DOC, follow_up, "<svg>Diagram</svg>")
            assert refused.value.status == 422
        return website.comment(form, headers)

    lib.calls.routes[f"POST {shared_docs._path(DOC, '/comments')}"] = write
    assert doc_questions.reply(db, helper, DOC, thread["id"], "First answer.")
    assert doc_questions.reply(db, helper, DOC, follow_up, "Plain answer.")
    assert len(thread["replies"]) == 3


@pytest.mark.parametrize("lost", [
    pytest.param(True, marks=pytest.mark.variant("two uncertain sibling posts cannot claim the same visible reply")),
    pytest.param(False, marks=pytest.mark.variant("a successful sibling post cannot confirm an earlier uncertain one")),
])
def test_legacy_failure_replies_settle_both_follow_ups(db, lib, assigned_helper, lost):
    helper, thread = assigned_helper
    website = Website(lib, keyed=False)
    path = f"POST {shared_docs._path(DOC, '/comments')}"
    questions = []
    for prompt in ("What ships first?", "What ships next?"):
        lib.comment({"rev": 1, "parent": thread["id"], "text": prompt}, {})
        questions.append(thread["replies"][-1]["id"])
        assert doc_questions.dispatch(db, DOC, questions[-1])["agent_id"] == helper.id
        assert db.pop_pending(helper.id)
    assert doc_questions.reply(db, helper, DOC, thread["id"], "The plan is in the summary.")
    doc_questions.turn_ended(db, helper, failed=True)

    responses = iter([(1, False), (int(lost), True)])

    def write(form, headers):
        website.lose, website.arrives = next(responses, (0, True))
        return website.comment(form, headers)

    lib.calls.routes[path] = write
    shared_docs.sync_open(db)
    assert sum(reply["text"] == doc_questions.UNAVAILABLE for reply in thread["replies"]) == 1
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert all(doc_questions.dispatch(db, DOC, q)["state"] == "unavailable" for q in questions)
    assert sum(reply["text"] == doc_questions.UNAVAILABLE for reply in thread["replies"]) == 2


def test_a_pane_listing_failure_does_not_break_shared_sync(db, lib, assigned_helper, monkeypatch):
    helper, question = assigned_helper
    db.update_agent(helper.id, headless=0)

    def unavailable(*args, **kwargs):
        raise tmux.TmuxTimeout("could not list the test pane")

    monkeypatch.setattr(agents, "owns_pane", unavailable)
    shared_docs.sync_open(db)
    assert doc_questions._assignment(db, DOC, question["id"], "user_1")["state"] == "sent"


def test_an_answer_stays_queued_when_the_posting_lock_is_held(db, lib, assigned_helper, monkeypatch):
    helper, question = assigned_helper

    def busy(*args, **kwargs):
        raise BlockingIOError

    with monkeypatch.context() as fault:
        fault.setattr(doc_questions.filelock, "locked", busy)
        assert doc_questions.reply(db, helper, DOC, question["id"], "The answer.") is False
    assert not question["replies"]
    shared_docs.sync_open(db)
    reply, = question["replies"]
    assert reply["from_supervisor"]
