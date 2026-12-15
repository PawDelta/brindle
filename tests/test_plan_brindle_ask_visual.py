from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from brindle import plans, visual_offers, visuals
from brindle.daemon.app import build_app
from test_plans import AUTH, TOKEN, messages, session  # noqa: F401 - fixture


@pytest.mark.parametrize("case", [
    pytest.param("available", marks=pytest.mark.variant("the plain case: the visual is linked by its URL")),
    pytest.param("by_title", marks=pytest.mark.variant("a plan can name the visual without a URL")),
    pytest.param("missing", marks=pytest.mark.variant("a referenced visual's page may have been removed")),
    pytest.param("deadline", marks=pytest.mark.variant("a visual lookup can fail after the question is received")),
    pytest.param("other_session", marks=pytest.mark.variant("an explicit ID cannot open another session's visual")),
])
def test_asking_to_see_the_plans_visual_finishes_the_thread(db, session, monkeypatch, case):
    boss, _ = session
    monkeypatch.setattr(visual_offers, "consume", lambda *args, **kwargs: None)
    publisher = boss
    if case == "other_session":
        publisher = replace(boss, id="other")
        db.add_agent(publisher)
    visual = visuals.publish(db, publisher, "Release flow", "<p>Release flow</p>")
    link = f"brindle://visual/{visual['id']}"
    reference = "Release flow" if case == "by_title" else f"[Release flow]({link})"
    plan = plans.propose(db, boss, f"# Release\n\nThe {reference} visual shows the steps.")
    if case == "missing":
        visuals.page(db, visual["id"], str(visual["rev"])).unlink()
    elif case == "deadline":
        def expired(*args):
            raise TimeoutError()

        monkeypatch.setattr(visuals, "page", expired)

    before = messages(db)
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        response = client.post(f"/v1/plans/{plan['id']}/comments", json={
            "rev": plan["rev"], "anchor": {"kind": "section", "section": "lede"},
            "text": "@brindle show me the visual", "question": True,
        })

    assert response.status_code == 200, response.json()
    thread, = response.json()["threads"]
    assert thread["question"]
    reply, = thread["replies"]
    if case in ("available", "by_title"):
        assert reply["from_supervisor"]
        assert link in reply["text"]
    else:
        assert reply["failed_question_id"] == thread["id"]
        assert link not in reply["text"]
    assert messages(db) == before
