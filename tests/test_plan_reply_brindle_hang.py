import asyncio
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from brindle.daemon.app import build_app
from brindle.pro import doc_questions
from brindle.service.errors import ServiceError
from test_plans import session  # noqa: F401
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
