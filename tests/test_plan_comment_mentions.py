"""Mentioned people get ordinary threads in the received-plan reader."""

import pytest

from brindle.pro import doc_questions
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401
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
