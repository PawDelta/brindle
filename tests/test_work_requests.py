"""Work requests from outside agents and teammates, and the restricted session they start (card a3;
docs/design/team-chat/spec.md, sections 5.6, 5.12 and 5.19)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB


@pytest.mark.team_chat("a3")
def test_a3_accepting_starts_a_session_under_the_restricted_preset_and_rejecting_sends_the_reason():
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    accepted = client.post("/v1/chat/requests/req_1/act",
                           json={"action": "accept", "expect": "submitted", "repo": "/work/search"})
    assert accepted.status_code == 200
    root = accepted.json()["session"]
    preset = db.conn.execute("SELECT value FROM settings WHERE key = ?", (f"session_preset:{root}",)).fetchone()
    assert preset is not None and preset[0] == "restricted"

    rejected = client.post("/v1/chat/requests/req_2/act",
                           json={"action": "reject", "expect": "submitted", "reason": "out of scope for this repo"})
    assert rejected.status_code == 200
    sent = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'act' ORDER BY seq DESC").fetchone()
    assert sent is not None and "out of scope for this repo" in sent[0]
