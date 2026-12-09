"""Files and the Library in Team chat (card l2; docs/design/team-chat/spec.md, sections 5.6 and 5.16)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from brindle import chat_verbs
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB


@pytest.mark.team_chat("l2")
def test_l2_a_member_without_access_gets_title_and_kind_only_and_a_supervisors_attachment_waits_for_its_owner_or_the_policy():
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    links = client.get("/v1/chat/library/doc_plan/links")
    assert links.status_code == 200
    (link,) = links.json()["links"]
    assert link["access"] is False
    assert set(link) <= {"doc", "title", "kind", "stage", "access"}          # title and kind, no content

    reply = chat_verbs.team_post_message({"conv": "c_general", "kind": "update", "text": "the plan",
                                          "files": ["plan.md"], "session": "root_1"})
    assert "waiting for" in reply
    state = db.conn.execute("SELECT state FROM plan_outbox WHERE kind = 'file'").fetchall()
    assert [row[0] for row in state] == ["held"]                             # not sent before the owner or policy
