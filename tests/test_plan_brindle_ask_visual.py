from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from brindle import plans, visual_offers, visuals
from brindle.daemon.app import build_app
from brindle.pro import analysis_docs as ad, auth, doc_questions, shared_docs
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import AUTH, TOKEN, messages, session  # noqa: F401 - fixture
from test_shared_plan_docs import DESIGN, DOC, TEAM, parts  # noqa: F401 - fixture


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


@pytest.mark.parametrize("case", [
    pytest.param("available", marks=pytest.mark.variant("the plain case on a shared plan: the visual is found and shown")),
    pytest.param("missing", marks=pytest.mark.variant("a missing local page must still get a terminal reply")),
    pytest.param("other_org", marks=pytest.mark.variant("a share in another org cannot authorize a local visual")),
    pytest.param("teammate", marks=pytest.mark.variant("the Library author must own the local share")),
    pytest.param("unreadable", marks=pytest.mark.variant("a malformed Library head can fail visual lookup")),
    pytest.param("reply_offline", marks=pytest.mark.variant("an interrupted reply write must recover in the same thread")),
    pytest.param("extended_outage", marks=pytest.mark.variant("the next sync must finish a reply if both immediate writes fail")),
    pytest.param("lost_reply", marks=pytest.mark.variant("a lost acknowledgement must not duplicate a saved reply")),
    pytest.param("omitted_thread", marks=pytest.mark.variant("a sparse comment response needs a fresh thread lookup")),
])
def test_asking_to_see_the_shared_plans_visual_finishes_the_thread(db, session, parts, pro_env, backend, monkeypatch, case):
    boss, _ = session
    pid, library, net = parts
    monkeypatch.setattr(visual_offers, "consume", lambda *args, **kwargs: None)
    visual = visuals.publish(db, boss, "Release flow", "<p>Release flow</p>")
    link = f"brindle://visual/{visual['id']}"
    shared_docs.share(db, pid, TEAM, **net)
    library.author = "user_1"
    library.content["sections"][0]["markdown"] = f"See the [release flow]({link})."
    monkeypatch.setattr(ad, "_session", lambda *args: (net["client"], net["store"]))
    if case == "missing":
        visuals.page(db, visual["id"], str(visual["rev"])).unlink()
    elif case == "other_org":
        db.conn.execute("UPDATE plan_shares SET org_id='elsewhere' WHERE plan_id=?", (pid,))
    elif case == "teammate":
        library.author = "teammate"

    def comment(form, headers):
        if case == "extended_outage" and "parent" in form:
            raise auth.TransportError("offline")
        if case in ("reply_offline", "lost_reply") and "parent" in form:
            backend.routes[f"POST {DESIGN}/comments"] = library.comment
            if case == "lost_reply":
                library.comment(form, headers)
            raise auth.TransportError("offline")
        status, view = library.comment(form, headers)
        if case == "unreadable" and "parent" not in form:
            view["lede"] = ["malformed"]
        elif case == "omitted_thread" and "parent" not in form:
            view["threads"] = []
        return status, view

    backend.routes[f"POST {DESIGN}/comments"] = comment

    dispatched = []
    monkeypatch.setattr(doc_questions, "after_reply", lambda **kwargs: dispatched.append(True))
    route = f"/v1/shared-designs/{DOC}"
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        response = client.post(f"{route}/comments", json={
            "rev": library.rev, "anchor": {"kind": "section", "section": "summary"},
            "text": "@brindle show me the visual", "question": True,
        })
        assert response.status_code == 200, response.json()
        shown = response.json()["threads"]
        if case == "extended_outage":
            backend.routes[f"POST {DESIGN}/comments"] = library.comment
            shared_docs.sync_open(db, **net)
        reloaded, = client.get(route).json()["threads"]

    assert reloaded["question"]
    reply, = reloaded["replies"]
    if case != "omitted_thread":
        thread, = shown
        assert reloaded["id"] == thread["id"]
        if case not in ("reply_offline", "lost_reply", "extended_outage"):
            assert thread["replies"] == [reply]
    found = case in ("available", "lost_reply")
    assert (link in reply["text"]) is found
    assert reply["from_supervisor"] is found
    assert not db.conn.execute("SELECT 1 FROM doc_visual_replies").fetchone()
    assert not dispatched
