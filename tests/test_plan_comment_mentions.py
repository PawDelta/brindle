"""Mentioned people get ordinary threads in the received-plan reader."""

import pytest

from brindle.pro import doc_questions
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401
from test_shared_plan_docs import DESIGN
from test_shared_reader import ROUTE, SECTION, app, lib  # noqa: F401


@pytest.mark.variant("a typed @name or @Supervisor on a received plan must post as a comment, not reach brindle")
def test_teammate_mentions_remain_in_the_shared_thread_without_asking_brindle(lib, app, monkeypatch):
    dispatched = []
    monkeypatch.setattr(doc_questions, "after_reply", lambda **kwargs: dispatched.append(kwargs))
    lib.rev = 4
    comments = ["@david can you check this?", "@Supervisor can you check this too?"]
    for i, text in enumerate(comments):
        body = {"rev": 4, "anchor": SECTION, "text": text, "client_id": f"comment-{i}"}
        if i == 1:
            # An older desktop app marks the @Supervisor alias as a question.
            body["question"] = True
        response = app.post(f"{ROUTE}/comments", json=body)
        assert response.status_code == 200, response.json()
        assert response.json()["threads"][-1]["text"] == text

    lib.rev = 5
    threads = app.get(ROUTE).json()["threads"]
    assert [thread["text"] for thread in threads] == comments
    assert not any(thread["question"] for thread in threads)
    assert not dispatched


@pytest.mark.variant("the author comments on a Library-only plan with an email-only reviewer and no local threads")
def test_library_author_can_see_a_rejected_mention_and_post_a_corrected_comment(db, lib, app):
    lib.author = "user_1"
    lib.rev = 4
    lib.reviewers = [{"sub": "davidflerner@example.test", "required": True}]
    assert app.get(ROUTE).json()["author"] == "person"

    post = f"POST {DESIGN}/comments"
    save = lib.calls.routes[post]
    lib.calls.routes[post] = lambda *_: (422, {"error": "invalid_request"})
    text = "@Davidflerner can you review?"
    anchor = {"kind": "text", "section": "summary", "start": 0, "quote": "Workers"}
    body = {"rev": lib.rev, "anchor": anchor, "text": text, "client_id": "rejected-comment"}
    refused = app.post(f"{ROUTE}/comments", json=body)
    assert refused.is_success
    [item] = refused.json()["outbox"]
    assert (item["state"], item["body"]["text"]) == ("refused", text)
    assert not lib.threads

    lib.calls.routes[post] = save
    corrected = {**body, "text": text + " Thanks!", "client_id": "corrected-comment"}
    sent = app.post(f"{ROUTE}/comments", json=corrected)
    assert sent.is_success
    [stored] = lib.threads
    [thread] = app.get(ROUTE).json()["threads"]
    assert (thread["id"], thread["author"], thread["text"]) == (stored["id"], "person", corrected["text"])
    assert sent.json()["outbox"][-1]["body"]["thread_item"] == stored["id"]
    assert db.conn.execute("SELECT COUNT(*) FROM plan_threads").fetchone()[0] == 0
