"""Local comment delivery when the first POST response is lost."""

from uuid import uuid4

from starlette.testclient import TestClient

from brindle import plans, visual_offers
from brindle.daemon.app import build_app
from test_plans import AUTH, PLAN, TOKEN, messages, session  # noqa: F401 - fixture


def test_repeated_comment_sent_once(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN)["id"]
    path = f"/v1/plans/{pid}"
    body = {"rev": 1, "anchor": {"kind": "section", "section": "s1"},
            "text": "Explain how to migrate existing presets.", "submission_id": str(uuid4())}
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(path + "/comments", json=body).status_code == 200
        posted = client.post(path + "/comments", json=body)
        assert posted.status_code == 200
        changed = client.post(path + "/comments", json={**body, "text": "Keep the presets."})
        edit = {"rev": 1, "section": "s2", "before": "Two workers.", "after": "Three workers."}
        assert client.post(path + "/edit", json=edit).status_code == 200
        replay = client.post(path + "/comments", json={**body, "rev": 2})
        assert replay.status_code == 200
        sent = client.post(path + "/decide", json={"rev": 2, "approved": False})
        assert sent.status_code == 200
    assert sum(message.count(body["text"]) for message in messages(db)) == 1
    assert changed.status_code == 409
    assert [t["sent"] for t in sent.json()["threads"]] == [True]
